// DQX for Mac: one window on the owner's server, showing the same page a browser shows.
// The app adds what a web page cannot do: read a picked file again when it changes, show system notices,
// and run the computer program that lets DQX hand this Mac work (Computer.swift).
import AppKit
import CryptoKit
import UniformTypeIdentifiers
import UserNotifications
import WebKit

/// The server's address. Plain http is only accepted on this Mac, where nothing is sent over a network.
func serverAddress(_ text: String) -> URL? {
    var text = text.trimmingCharacters(in: .whitespacesAndNewlines)
    if !text.contains("://") { text = "https://" + text }
    guard let parts = URLComponents(string: text), let host = parts.host, !host.isEmpty, parts.user == nil,
          parts.scheme == "https" || (parts.scheme == "http" && host == "localhost") else { return nil }
    var origin = URLComponents()
    origin.scheme = parts.scheme
    origin.host = host
    origin.port = parts.port
    origin.path = "/"
    return origin.url
}

/// Optional provisioning for a personal server reached through an existing SSH alias.
/// The app never accepts a host, port, credential or command from a deep link.
private struct LocalProfile: Decodable, Sendable {
    let alias: String
    let localPort: UInt16
    let remotePort: UInt16
    let relayPort: UInt16
    let directory: String

    static func installed() -> LocalProfile? {
        guard let path = Bundle.main.object(forInfoDictionaryKey: "DQXLocalProfile") as? String,
              let bytes = FileManager.default.contents(atPath: path),
              let config = try? JSONDecoder().decode(Self.self, from: bytes),
              config.alias.range(of: "^[a-zA-Z0-9][a-zA-Z0-9._-]*$", options: .regularExpression) != nil
        else { return nil }
        return config
    }

    var address: URL { URL(string: "http://localhost:\(localPort)/")! }

    func token() -> String? {
        let path = directory + "/access"
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: path),
              attrs[.type] as? FileAttributeType == .typeRegular,
              (attrs[.posixPermissions] as? NSNumber)?.intValue == 0o600,
              (attrs[.ownerAccountID] as? NSNumber)?.uint32Value == getuid(),
              let data = FileManager.default.contents(atPath: path) else { return nil }
        return String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    func connect() -> Bool {
        func ssh(_ arguments: [String]) -> Bool {
            let task = Process()
            task.executableURL = URL(fileURLWithPath: "/usr/bin/ssh")
            task.arguments = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-S", directory + "/unified.sock"] + arguments + [alias]
            task.standardInput = FileHandle.nullDevice
            task.standardOutput = FileHandle.nullDevice
            task.standardError = FileHandle.nullDevice
            do { try task.run() } catch { return false }
            task.waitUntilExit()
            return task.terminationStatus == 0
        }
        return ssh(["-O", "check"]) || ssh(["-o", "ConnectTimeout=10", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=25", "-o", "ServerAliveCountMax=4", "-M", "-fNT",
            "-L", "localhost:\(localPort):localhost:\(remotePort)",
            "-L", "localhost:\(relayPort):localhost:\(relayPort)"])
    }
}

/// A file the owner picked and handed to a task.
struct Followed: Codable, Equatable {
    let ref: String
    let server: String
    let path: String
    var digest: String
}

enum Material {
    static let extensions = ["txt", "md", "markdown", "ics", "eml", "csv", "tsv", "json", "xlsx", "docx"]
    static let limit = 1024 * 1024

    @MainActor
    static func choose() async -> URL? {
        let panel = NSOpenPanel()
        panel.message = "DQX 只读这一个文件，不会改它。"
        panel.prompt = "交给 DQX"
        panel.allowsMultipleSelection = false
        panel.resolvesAliases = false
        panel.allowedContentTypes = extensions.compactMap { UTType(filenameExtension: $0) }
        NSApp.activate()
        return await panel.begin() == .OK ? panel.url : nil
    }

    /// Checked at every read: the entry behind a picked name can be replaced later, for example by a link to another file.
    static func read(_ file: URL) -> Data? {
        let file = URL(fileURLWithPath: file.path)
        guard extensions.contains(file.pathExtension.lowercased()), !file.lastPathComponent.hasPrefix("."),
              let info = try? file.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey, .isAliasFileKey, .fileSizeKey]),
              info.isRegularFile == true, info.isSymbolicLink != true, info.isAliasFile != true,
              let size = info.fileSize, size <= limit, let data = try? Data(contentsOf: file), data.count <= limit else { return nil }
        return data
    }

    static func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}

@MainActor
final class DQX: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let defaults = UserDefaults.standard
    private let profile = LocalProfile.installed()
    private var forwarded = false
    private let status = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    let computer = Computer()
    private let computerLine = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    private var pairItem: NSMenuItem!
    private var forgetItem: NSMenuItem!
    private(set) var web: WKWebView!
    private(set) var window: NSWindow!
    private let offline = NSStackView()
    private var picked: [String: (file: URL, digest: String)] = [:]
    private var connecting = false
    private var listening = false
    private var watching: Task<Void, Never>?
    private var retry: Task<Void, Never>?
    /// Where the page keeps its login. The check uses one that forgets.
    var store = WKWebsiteDataStore.default()
    var chooseFile: @MainActor () async -> URL? = Material.choose
    var announce: @MainActor (_ id: String, _ text: String, _ route: String) -> Void = DQX.systemNotice
    var openOutside: @MainActor (URL) -> Void = { NSWorkspace.shared.open($0) }

    /// `-server <address>` on the command line wins over the saved one.
    private var server: URL? { defaults.string(forKey: "server").flatMap(serverAddress) ?? profile?.address }

    private var followed: [Followed] {
        get { defaults.data(forKey: "followed").flatMap { try? JSONDecoder().decode([Followed].self, from: $0) } ?? [] }
        set { defaults.set(try? JSONEncoder().encode(newValue), forKey: "followed") }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenus()
        buildWindow()
        if Bundle.main.bundleIdentifier != nil { UNUserNotificationCenter.current().delegate = self }
        computer.changed = { [weak self] in self?.showComputer() }
        computer.start()
        showComputer()
        if server == nil { askServer() } else { load() }
        show()
    }

    // A public URL can only reveal the settings of the already configured server.
    // The one-time pairing secret stays in the authenticated web view.
    func application(_ application: NSApplication, open urls: [URL]) {
        guard urls.contains(where: { $0.absoluteString == "dqx://connect" || $0.absoluteString == "dqx://connect/" }) else { return }
        connecting = true
        if web != nil, !web.isLoading, web.url != nil { openComputerSettings() }
        if window != nil { show() }
    }

    private func openComputerSettings() {
        connecting = false
        visit("#/settings?mac")
    }

    func applicationWillTerminate(_ notification: Notification) { computer.terminate() }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        show()
        return true
    }

    /// Closing the window leaves DQX in the menu bar, still following files.
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    // MARK: window

    private func buildWindow() {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = store
        // The page keeps its connection while the window is closed; otherwise notices would stop.
        configuration.preferences.inactiveSchedulingPolicy = .none
        configuration.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "dqx")
        web = WKWebView(frame: .zero, configuration: configuration)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.allowsMagnification = true

        let shell = NSColor(name: nil) { look in
            look.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
                ? NSColor(srgbRed: 0x11 / 255, green: 0x16 / 255, blue: 0x1e / 255, alpha: 1)
                : NSColor(srgbRed: 0xe3 / 255, green: 0xed / 255, blue: 0xef / 255, alpha: 1)
        }
        web.underPageBackgroundColor = shell

        let text = NSTextField(labelWithString: "连不上 DQX 的服务器，正在重试。")
        text.font = .systemFont(ofSize: 15)
        offline.orientation = .vertical
        offline.spacing = 14
        offline.setViews([text, NSButton(title: "换服务器…", target: self, action: #selector(askServer))], in: .center)
        offline.isHidden = true

        let content = NSView()
        for view in [web!, offline] as [NSView] {
            view.translatesAutoresizingMaskIntoConstraints = false
            content.addSubview(view)
            NSLayoutConstraint.activate([
                view.leadingAnchor.constraint(equalTo: content.leadingAnchor), view.trailingAnchor.constraint(equalTo: content.trailingAnchor),
                view.topAnchor.constraint(equalTo: content.topAnchor), view.bottomAnchor.constraint(equalTo: content.bottomAnchor),
            ])
        }
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1180, height: 800),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "DQX"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.backgroundColor = shell
        window.isReleasedWhenClosed = false
        window.contentMinSize = NSSize(width: 380, height: 520)
        window.contentView = content
        window.center()
        window.setFrameAutosaveName("main")
        window.delegate = self
    }

    private func buildMenus() {
        let mark = NSImage(systemSymbolName: "leaf.fill", accessibilityDescription: "DQX")
        mark?.isTemplate = true
        status.button?.image = mark
        let tray = NSMenu()
        tray.autoenablesItems = false
        computerLine.isEnabled = false
        tray.addItem(computerLine)
        pairItem = tray.addItem(withTitle: "配对这台电脑…", action: #selector(pairComputer), keyEquivalent: "")
        forgetItem = tray.addItem(withTitle: "断开这台电脑", action: #selector(forgetComputer), keyEquivalent: "")
        for item in [pairItem, forgetItem] { item?.target = self }
        tray.addItem(.separator())
        tray.addItem(withTitle: "打开 DQX", action: #selector(show), keyEquivalent: "").target = self
        tray.addItem(withTitle: "换服务器…", action: #selector(askServer), keyEquivalent: "").target = self
        tray.addItem(.separator())
        tray.addItem(withTitle: "退出", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "")
        status.menu = tray

        let app = NSMenu()
        app.addItem(withTitle: "换服务器…", action: #selector(askServer), keyEquivalent: ",").target = self
        app.addItem(.separator())
        app.addItem(withTitle: "隐藏 DQX", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        app.addItem(withTitle: "退出 DQX", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let edit = NSMenu(title: "编辑")
        edit.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        edit.addItem(.separator())
        edit.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        let view = NSMenu(title: "窗口")
        view.addItem(withTitle: "重新载入", action: #selector(load), keyEquivalent: "r").target = self
        view.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        view.addItem(withTitle: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        let bar = NSMenu()
        for menu in [app, edit, view] {
            let item = NSMenuItem()
            item.submenu = menu
            bar.addItem(item)
        }
        NSApp.mainMenu = bar
    }

    @objc func show() {
        NSApp.activate()
        window.makeKeyAndOrderFront(nil)
    }

    @objc func load() {
        retry?.cancel()
        guard let server else { return }
        if let profile, profile.address == server {
            forwarded = false
            retry = Task { [weak self] in
                let connected = await Task.detached { profile.connect() }.value
                guard let self, !Task.isCancelled, self.server == server else { return }
                guard connected else { lost(); return }
                forwarded = true
                let start = connecting ? "#/settings?mac" : "#/chat"
                web.load(URLRequest(url: URL(string: start, relativeTo: server)!.absoluteURL))
            }
        } else {
            web.load(URLRequest(url: server))
        }
    }

    @objc private func askServer() {
        let alert = NSAlert()
        alert.messageText = "DQX 的服务器地址"
        alert.informativeText = "和你在浏览器里打开的地址一样，https 开头。"
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
        field.placeholderString = "https://"
        field.stringValue = server?.absoluteString ?? ""
        alert.accessoryView = field
        alert.window.initialFirstResponder = field
        alert.addButton(withTitle: "连接")
        alert.addButton(withTitle: "取消")
        NSApp.activate()
        while alert.runModal() == .alertFirstButtonReturn {
            if let address = serverAddress(field.stringValue) {
                defaults.set(address.absoluteString, forKey: "server")
                load()
                return
            }
            alert.informativeText = "这个地址用不了。要 https 开头；只有这台 Mac 自己的地址可以用 http。"
        }
        if server == nil { offline.isHidden = false }
    }

    private func lost() {
        listening = false
        web.isHidden = true
        offline.isHidden = false
        retry?.cancel()
        retry = Task { [weak self] in
            try? await Task.sleep(for: .seconds(5))
            if !Task.isCancelled { self?.load() }
        }
    }

    /// Opens a place in the page. Only the part after # is taken, so a notice cannot lead anywhere else.
    func visit(_ route: String) {
        show()
        guard route.hasPrefix("#/") else { return }
        web.callAsyncJavaScript("location.hash = route", arguments: ["route": route], in: nil, in: .page, completionHandler: nil)
    }

    // MARK: this Mac as DQX's computer

    private func showComputer() {
        computerLine.title = Computer.text(computer.status, retryIn: computer.retryIn)
        pairItem.isEnabled = computer.canPair
        forgetItem.isEnabled = computer.canForget
    }

    @objc private func pairComputer() {
        let alert = NSAlert()
        alert.messageText = "配对这台电脑"
        alert.informativeText = "在 DQX 的设置里生成配对链接，复制以后贴在这里。链接 10 分钟内有效，只能用一次。"
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 360, height: 24))
        field.placeholderString = "dqx://pair?…"
        alert.accessoryView = field
        alert.window.initialFirstResponder = field
        alert.addButton(withTitle: "配对")
        alert.addButton(withTitle: "取消")
        NSApp.activate()
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let uri = field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        Task {
            let result = await computer.pair(uri)
            tell(result.ok ? "配对好了" : "没配上", result.text)
        }
    }

    @objc private func forgetComputer() {
        let alert = NSAlert()
        alert.messageText = "断开这台电脑？"
        alert.informativeText = "DQX 以后不能再让这台 Mac 干活，正在跑的活会停下。本机的密钥会删掉，要再用得重新配对。"
        alert.addButton(withTitle: "断开")
        alert.addButton(withTitle: "取消")
        NSApp.activate()
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        Task {
            let result = await computer.forget()
            tell(result.ok ? "断开了" : "没断开", result.text)
        }
    }

    private func tell(_ title: String, _ text: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = text
        NSApp.activate()
        alert.runModal()
    }

    // MARK: followed files

    private func startWatching() {
        listening = true
        guard watching == nil else { return }
        watching = Task { [weak self] in
            var seen: [String: String] = [:]
            var later: [String: Date] = [:]
            while !Task.isCancelled {
                await self?.sendChanges(&seen, &later)
                try? await Task.sleep(for: .seconds(2))
            }
        }
    }

    /// A file is sent once it reads the same twice in a row, so a save in progress is never picked up half written.
    private func sendChanges(_ seen: inout [String: String], _ later: inout [String: Date]) async {
        guard listening, let server else { return }
        for file in followed where file.server == server.absoluteString {
            if let wait = later[file.ref], wait > .now { continue }
            let path = URL(fileURLWithPath: file.path)
            guard let data = await Task.detached(operation: { Material.read(path) }).value else { continue }
            let digest = Material.digest(data)
            guard digest != file.digest, seen.updateValue(digest, forKey: file.ref) == digest else { continue }
            do {
                let wanted = try await web.callAsyncJavaScript(
                    "return await window.dqxFileChanged(ref, content)",
                    arguments: ["ref": file.ref, "content": data.base64EncodedString()], in: nil, contentWorld: .page) as? Bool
                if wanted == false {
                    followed.removeAll { $0 == file }
                } else if let index = followed.firstIndex(of: file) {
                    followed[index].digest = digest
                }
                later[file.ref] = nil
            } catch {
                later[file.ref] = .now + 60
            }
        }
    }

    // MARK: notices

    private static func systemNotice(id: String, text: String, route: String) {
        Task {
            let center = UNUserNotificationCenter.current()
            guard (try? await center.requestAuthorization(options: [.alert, .sound])) == true else { return }
            let content = UNMutableNotificationContent()
            content.title = "DQX"
            content.body = text
            content.sound = .default
            content.userInfo = ["route": route]
            try? await center.add(UNNotificationRequest(identifier: id, content: content, trigger: nil))
        }
    }
}

// MARK: what the page may ask for

extension DQX: WKScriptMessageHandlerWithReply {
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) async -> (Any?, String?) {
        let origin = message.frameInfo.securityOrigin
        guard message.frameInfo.isMainFrame, let server, origin.protocol == server.scheme, origin.host == server.host,
              origin.port == server.port ?? 0, let body = message.body as? [String: Any] else { return (nil, "refused") }
        switch body["type"] as? String {
        case "localLogin":
            guard forwarded, let profile, profile.address == server, let token = profile.token() else { return (NSNull(), nil) }
            return (token, nil)
        case "ready":
            startWatching()
        case "pair":
            guard let uri = body["uri"] as? String, uri.hasPrefix("dqx://pair?"), uri.utf8.count < 4096,
                  let parts = URLComponents(string: uri)?.queryItems,
                  let relay = parts.first(where: { $0.name == "server" })?.value.flatMap(URL.init(string:)),
                  let host = relay.host, let key = parts.first(where: { $0.name == "host" })?.value,
                  computer.canPair else { return (nil, "not available") }
            let alert = NSAlert()
            alert.messageText = "允许这台 Mac 连接 DQX 吗？"
            alert.informativeText = "核对网页上的设备码 " + key.suffix(6) + "。中继地址为 " + host + "。连接后你可以选择允许哪位助手使用这台 Mac。分享文件时由你选择。"
            alert.addButton(withTitle: "连接")
            alert.addButton(withTitle: "取消")
            guard alert.runModal() == .alertFirstButtonReturn else { return (false, nil) }
            let result = await computer.pair(uri)
            if !result.ok { return (nil, result.text) }
            return (true, nil)
        case "pick":
            guard let file = await chooseFile() else { return (NSNull(), nil) }
            guard let data = Material.read(file) else {
                return (nil, "读不了这个文件。要 1 MB 以内的原文件，不能是替身。")
            }
            let key = UUID().uuidString
            picked[key] = (file, Material.digest(data))
            return (["key": key, "name": file.lastPathComponent, "content": data.base64EncodedString()], nil)
        case "follow":
            guard let key = body["key"] as? String, let ref = body["ref"] as? String,
                  let (file, digest) = picked.removeValue(forKey: key) else { return (nil, "unknown file") }
            followed.append(Followed(ref: ref, server: server.absoluteString, path: file.path, digest: digest))
        case "notify":
            guard let id = body["id"] as? String, let text = body["text"] as? String,
                  let route = body["route"] as? String else { return (nil, "bad notice") }
            if !(NSApp.isActive && window.isVisible) { announce(id, text, route) }
        default:
            return (nil, "unknown request")
        }
        return (NSNull(), nil)
    }
}

extension DQX: WKNavigationDelegate, WKUIDelegate {
    /// The window only ever shows the owner's server. Every other link opens in the default browser.
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction) async -> WKNavigationActionPolicy {
        guard let url = action.request.url else { return .cancel }
        if action.targetFrame?.isMainFrame == false { return .allow }
        if action.targetFrame != nil, let server, url.scheme == server.scheme, url.host == server.host, url.port == server.port { return .allow }
        if action.navigationType == .linkActivated, ["https", "http", "mailto"].contains(url.scheme) { openOutside(url) }
        return .cancel
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) { listening = false }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        web.isHidden = false
        offline.isHidden = true
        if connecting { openComputerSettings() }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        if (error as NSError).code != NSURLErrorCancelled { lost() }
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { load() }
}

extension DQX: UNUserNotificationCenterDelegate {
    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse) async {
        let route = response.notification.request.content.userInfo["route"] as? String ?? "#/"
        await visit(route)
    }
}
