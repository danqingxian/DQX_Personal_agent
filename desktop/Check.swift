// Drives the real window against a running page: the offline mock, or a server given to `desktop/check.sh`.
// Only what reaches outside the app is replaced: the file panel, the notice and the browser.
import AppKit
import WebKit

@main
enum Check {
    @MainActor
    static func main() {
        let dqx = DQX()
        dqx.store = .nonPersistent()
        NSApplication.shared.setActivationPolicy(.accessory)
        NSApplication.shared.delegate = dqx
        Task { await run(dqx) }
        withExtendedLifetime(dqx) { NSApplication.shared.run() }
    }

    @MainActor
    private static func run(_ dqx: DQX) async {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent("dqx-check-\(UUID().uuidString)")
        let file = folder.appendingPathComponent("报价.txt")
        var told: [String] = []
        var outside: [URL] = []
        var wanted: URL? = file
        dqx.chooseFile = { wanted }
        dqx.announce = { _, text, route in told.append("\(text) \(route)") }
        dqx.openOutside = { outside.append($0) }

        func js(_ code: String) async -> Any? {
            guard let web = dqx.web else { return nil }  // The app is still starting.
            return try? await web.callAsyncJavaScript(code, arguments: [:], in: nil, contentWorld: .page)
        }
        func until(_ what: String, seconds: Double = 12, _ done: () async -> Bool) async {
            let end = Date.now + seconds
            while Date.now < end {
                if await done() { return print("ok   \(what)") }
                try? await Task.sleep(for: .milliseconds(150))
            }
            print("FAIL \(what)")
            print(await js("return location.href + '\\n' + document.body.innerText") as? String ?? "no page")
            try? FileManager.default.removeItem(at: folder)
            exit(1)
        }
        func press(_ label: String) async -> Bool {
            await js("const b = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === '\(label)' && !b.disabled); b?.click(); return !!b") as? Bool == true
        }
        func type(_ field: String, _ text: String) async {
            _ = await js("""
                const box = document.querySelector('\(field)');
                Object.getOwnPropertyDescriptor(Object.getPrototypeOf(box), 'value').set.call(box, '\(text)');
                box.dispatchEvent(new Event('input', {bubbles: true}));
                """)
        }
        func page(has text: String) async -> Bool { await js("return document.body.innerText.includes('\(text)')") as? Bool == true }

        try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        try? Data("第一版".utf8).write(to: file)
        for (text, good) in [("dqx.example.com", true), ("http://localhost:8787", true), ("http://dqx.example.com", false),
                             ("https://me@" + "dqx.example.com", false), ("file:///etc/hosts", false), ("", false)] {
            await until("address \(text.isEmpty ? "(empty)" : text) is \(good ? "taken" : "refused")", seconds: 0.2) { (serverAddress(text) != nil) == good }
        }

        let token = ProcessInfo.processInfo.environment["DQX_CHECK_TOKEN"]
        if let token {
            await until("the server asks who it is") { await page(has: "访问令牌") }
            await type("input", token)
            await until("and lets the owner in") { await press("连接") }
        }
        await until("the page loads in the window") { await page(has: "任务") }
        _ = await js("location.hash = '#/new'")
        await until("a local file is picked") { await press("文件") }
        await until("and shown by name") { await page(has: "报价.txt") }
        _ = await js("""
            window.sent = [];
            const real = window.dqxFileChanged;
            window.dqxFileChanged = async (ref, content) => {
              sent.push(new TextDecoder().decode(Uint8Array.from(atob(content), c => c.charCodeAt(0))));
              return window.gone ? false : real(ref, content);
            }
            """)
        try? Data("第二版".utf8).write(to: file)
        await until("a saved change is sent") { await js("return sent.join()") as? String == "第二版" }

        dqx.window.performClose(nil)
        try? Data("第三版".utf8).write(to: file)
        await until("also while the window is closed") { await js("return sent.join()") as? String == "第二版,第三版" }
        let other = folder.appendingPathComponent("别的.txt")
        try? Data("没选过的文件".utf8).write(to: other)
        try? FileManager.default.removeItem(at: file)
        try? FileManager.default.createSymbolicLink(at: file, withDestinationURL: other)
        try? await Task.sleep(for: .seconds(5))
        await until("a link put in its place is not read") { await js("return sent.length") as? Int == 2 }
        wanted = file
        _ = await js("window.refused = ''; try { await webkit.messageHandlers.dqx.postMessage({type: 'pick'}) } catch (e) { refused = String(e) }")
        await until("nor can a link be picked") { (await js("return refused") as? String)?.contains("读不了") == true }

        await type("textarea.task-goal", "比一比报价")
        _ = await js("document.querySelector('.task-watch input').click()")
        await until("a task is handed over with the window closed") { await press("交给 DQX") }
        _ = await js("location.hash = '#/'")
        await until("its result is announced without saying what it is") { told.contains { $0.hasPrefix("有一件任务更新了 #/task/") } }
        if token != nil {  // The mock does not read files again.
            let first = told.count
            try? FileManager.default.removeItem(at: file)
            try? Data("第四版".utf8).write(to: file)
            await until("saving the file brings a new version of the page", seconds: 30) { told.count > first }
        }
        dqx.visit("https://evil.example")
        dqx.visit("#/tasks")
        await until("a notice opens its place in the page") { await js("return location.hash") as? String == "#/tasks" && dqx.window.isVisible }

        _ = await js("const a = document.createElement('a'); a.href = 'https://example.com/x'; a.target = '_blank'; document.body.append(a); a.click()")
        await until("links open in the browser") { outside.map(\.absoluteString) == ["https://example.com/x"] }
        _ = await js("location.href = 'https://example.com/y'")
        try? await Task.sleep(for: .seconds(1))
        await until("the window stays on the server") { dqx.web.url?.host == "localhost" && outside.count == 1 }

        try? FileManager.default.removeItem(at: folder)
        exit(0)
    }
}
