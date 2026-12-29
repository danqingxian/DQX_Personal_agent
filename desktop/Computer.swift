// The computer program: `python -m computer.mac` from the DQX repository, run as a child so DQX can hand this Mac work.
// The app only starts it, restarts it when it stops, shows its status, and runs `pair` and `forget` for the owner.
import Foundation

@MainActor
final class Computer {
    /// The repository, written into Info.plist by build.sh. The check build has no Info.plist, so it never starts the program.
    let repository: URL?
    /// What the program last said: connecting, online, offline, refused, revoked, unpaired or busy; or why it is not running.
    private(set) var status = "starting"
    private(set) var retryIn = 0
    var changed: () -> Void = {}
    private var child: Process?
    private var started = Date.distantPast
    private var delay = 1
    private var restart: Task<Void, Never>?

    init(repository: URL? = (Bundle.main.object(forInfoDictionaryKey: "DQXRepository") as? String).map { URL(fileURLWithPath: $0) }) {
        self.repository = repository
    }

    /// Pairing needs no pairing yet; when the status cannot tell, the program says why it refuses.
    var canPair: Bool { ["unpaired", "stopped", "busy"].contains(status) }
    /// A revoked Mac keeps its key until the owner forgets it, so forgetting stays open then too.
    var canForget: Bool { !["unpaired", "missing", "starting"].contains(status) }

    func start() {
        restart?.cancel()
        guard child == nil else { return }
        guard let process = command(["run"]) else { return say("missing") }
        let output = Pipe()
        process.standardOutput = output
        process.standardError = Computer.logFile()
        process.terminationHandler = { [weak self] process in
            Task { @MainActor in self?.ended(process) }
        }
        // Launched here, not in a task, so a `stop()` right after always finds it running.
        do {
            try process.run()
        } catch {
            NSLog("DQX: the computer program did not start: \(error)")
            return say("missing")
        }
        child = process
        started = .now
        Task { [weak self] in
            do {
                for try await line in output.fileHandleForReading.bytes.lines { self?.heard(line) }
            } catch {}
        }
    }

    /// SIGTERM, then wait for the program to stop its work and exit.
    func stop() async {
        restart?.cancel()
        guard let process = child else { return }
        child = nil
        process.terminate()
        let end = Date.now + 10
        while process.isRunning, Date.now < end { try? await Task.sleep(for: .milliseconds(100)) }
        if process.isRunning { kill(process.processIdentifier, SIGKILL) }
    }

    /// On quit: the program stops its own work after SIGTERM, so the app need not wait.
    func terminate() {
        restart?.cancel()
        child?.terminate()
        child = nil
    }

    /// Pairs with the DQX in `uri`. Returns whether it worked, and what to tell the owner.
    func pair(_ uri: String) async -> (ok: Bool, text: String) {
        await stop()
        defer { start() }
        return await once(["pair", "-"], input: uri)
    }

    /// Asks DQX to revoke this Mac, then deletes the key either way.
    func forget() async -> (ok: Bool, text: String) {
        await stop()
        defer { start() }
        return await once(["forget"])
    }

    private func command(_ arguments: [String]) -> Process? {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        // Apps opened from Finder get only the system PATH.
        let uv = ["\(home)/.local/bin/uv", "/opt/homebrew/bin/uv", "/usr/local/bin/uv", "\(home)/.cargo/bin/uv"]
            .first { FileManager.default.isExecutableFile(atPath: $0) }
        guard let repository, let uv else { return nil }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: uv)
        process.arguments = ["run", "--frozen", "--project", repository.path, "python", "-m", "computer.mac"] + arguments
        // The repository is not an installed package; `computer` imports only from its root.
        process.currentDirectoryURL = repository
        return process
    }

    private func once(_ arguments: [String], input: String? = nil) async -> (ok: Bool, text: String) {
        guard let process = command(arguments) else { return (false, Computer.text("missing")) }
        let output = Pipe(), errors = Pipe()
        let pipe = Pipe()
        if input != nil { process.standardInput = pipe }
        process.standardOutput = output
        process.standardError = errors
        do { try process.run() } catch { return (false, "电脑程序起不来：\(error.localizedDescription)") }
        if let input {
            pipe.fileHandleForWriting.write(Data(input.utf8))
            pipe.fileHandleForWriting.closeFile()
        }
        let said = Task.detached { output.fileHandleForReading.readDataToEndOfFile() }
        let logged = Task.detached { errors.fileHandleForReading.readDataToEndOfFile() }
        let (text, log) = await (said.value, logged.value)
        await Task.detached { process.waitUntilExit() }.value
        let message = String(decoding: text, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        let last = String(decoding: log, as: UTF8.self).split(separator: "\n").last.map(String.init) ?? "没有输出"
        return (process.terminationStatus == 0, message.isEmpty ? "电脑程序出错了：\(last)" : message)
    }

    private func heard(_ line: String) {
        guard let data = line.data(using: .utf8),
              let said = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let status = said["status"] as? String else { return }
        if status == "online" { delay = 1 }
        say(status)
    }

    private func ended(_ process: Process) {
        guard child === process else { return }  // stopped on purpose
        child = nil
        if Date.now.timeIntervalSince(started) > 60 { delay = 1 }
        retryIn = delay
        // A program that found another one running says so before it exits; keep showing that.
        say(status == "busy" ? "busy" : "stopped")
        restart = Task { [weak self, delay] in
            try? await Task.sleep(for: .seconds(delay))
            if !Task.isCancelled { self?.start() }
        }
        delay = min(delay * 2, 60)
    }

    private func say(_ status: String) {
        self.status = status
        changed()
    }

    /// The status line in the menu.
    static func text(_ status: String, retryIn: Int = 0) -> String {
        switch status {
        case "starting", "connecting": return "这台 Mac：正在连 DQX…"
        case "online": return "这台 Mac：已连上 DQX"
        case "offline": return "这台 Mac：连不上 DQX，正在重试"
        case "refused": return "DQX 不认这台 Mac 的清单（两边版本可能不一致）"
        case "revoked": return "这台 Mac：DQX 已经断开它。先「断开这台电脑」，再重新配对"
        case "unpaired": return "这台 Mac：还没配对"
        case "busy": return "这台 Mac：另一个 DQX 电脑程序正在运行"
        case "stopped": return "这台 Mac：电脑程序停了，\(retryIn) 秒后重开"
        default: return "这台 Mac：找不到 DQX 的代码或 uv"
        }
    }

    /// The program's log, for finding out why it stopped; the menu shows only the status.
    private static func logFile() -> FileHandle? {
        let folder = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/DQX")
        let file = folder.appendingPathComponent("computer.log")
        try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        if !FileManager.default.fileExists(atPath: file.path) {
            FileManager.default.createFile(atPath: file.path, contents: nil, attributes: [.posixPermissions: 0o600])
        }
        let handle = try? FileHandle(forWritingTo: file)
        _ = try? handle?.seekToEnd()
        return handle
    }
}
