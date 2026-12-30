// Scout.app: a native window around Scout's local web UI.
//
// On launch it starts the bundled Python (`python -m scout.desktop`) on a free
// loopback port, waits for it to answer, and shows it. Quitting stops it. All
// file handling lives in scout/desktop.py; this file is only the Mac parts:
// the window, menus, the API-key sheet, downloads and links.

import Cocoa
import WebKit

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate,
    WKUIDelegate, WKDownloadDelegate
{
    private var window: NSWindow!
    private var web: WKWebView!
    private var spinner: NSProgressIndicator!
    private var status: NSTextField!
    private var server: Process?
    private var port: UInt16 = 0
    private var quitting = false
    private var downloads: [ObjectIdentifier: URL] = [:]

    private let library = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library")
    private var workspace: URL {
        library.appendingPathComponent("Application Support/Scout")
    }
    private var logFile: URL { library.appendingPathComponent("Logs/Scout/server.log") }
    private var envFile: URL { workspace.appendingPathComponent(".env") }

    // MARK: Lifecycle

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()
        buildWindow()
        startServer()
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ note: Notification) {
        quitting = true
        stopServer()
    }

    private func buildWindow() {
        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1360, height: 880),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false)
        window.title = "Scout"
        window.minSize = NSSize(width: 800, height: 560)
        window.backgroundColor = NSColor(red: 0.957, green: 0.922, blue: 0.878, alpha: 1)
        window.appearance = NSAppearance(named: .aqua)  // Scout has one, light, look
        window.center()
        window.setFrameAutosaveName("ScoutMain")

        web = WKWebView(frame: window.contentView!.bounds)
        web.autoresizingMask = [.width, .height]
        web.navigationDelegate = self
        web.uiDelegate = self
        web.isHidden = true
        window.contentView!.addSubview(web)

        spinner = NSProgressIndicator()
        spinner.style = .spinning
        spinner.startAnimation(nil)
        status = NSTextField(wrappingLabelWithString: "")
        status.alignment = .center
        status.isSelectable = false
        let stack = NSStackView(views: [spinner, status])
        stack.orientation = .vertical
        stack.spacing = 16
        stack.translatesAutoresizingMaskIntoConstraints = false
        window.contentView!.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: window.contentView!.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: window.contentView!.centerYAnchor),
            stack.widthAnchor.constraint(lessThanOrEqualToConstant: 480),
        ])
        window.makeKeyAndOrderFront(nil)
    }

    // MARK: Server

    private func startServer() {
        web.isHidden = true
        spinner.isHidden = false
        let firstRun = !FileManager.default.fileExists(atPath: envFile.path)
        status.stringValue = firstRun
            ? "Setting up Scout. The first launch can take a minute."
            : "Opening Scout…"

        port = freePort()
        let resources = Bundle.main.resourceURL!
        let process = Process()
        process.executableURL = resources.appendingPathComponent("python/bin/python3")
        process.arguments = ["-m", "scout.desktop", "--port", String(port)]
        process.currentDirectoryURL = resources.appendingPathComponent("app")
        var env = ProcessInfo.processInfo.environment
        // The user's own Python setup must not leak into the bundled one.
        for key in env.keys where key.hasPrefix("PYTHON") { env[key] = nil }
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONUTF8"] = "1"
        process.environment = env

        try? FileManager.default.createDirectory(
            at: logFile.deletingLastPathComponent(), withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: logFile.path, contents: nil)
        if let log = try? FileHandle(forWritingTo: logFile) {
            process.standardOutput = log
            process.standardError = log
        }
        process.standardInput = FileHandle.nullDevice
        process.terminationHandler = { [weak self] ended in
            DispatchQueue.main.async {
                guard let self = self, self.server === ended, !self.quitting else { return }
                self.server = nil
                self.showFailure()
            }
        }
        server = process
        do {
            try process.run()
            waitUntilReady(process)
        } catch {
            server = nil
            showFailure()
        }
    }

    private func stopServer() {
        guard let process = server else { return }
        server = nil
        guard process.isRunning else { return }
        process.terminate()
        process.waitUntilExit()
    }

    /// A port nothing is using, so Scout never collides with another local app.
    private func freePort() -> UInt16 {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        defer { close(fd) }
        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        var size = socklen_t(MemoryLayout<sockaddr_in>.size)
        let ok = withUnsafeMutablePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, size) == 0 && getsockname(fd, $0, &size) == 0
            }
        }
        return ok ? UInt16(bigEndian: addr.sin_port) : 8511
    }

    private func waitUntilReady(_ process: Process) {
        guard server === process else { return }
        var request = URLRequest(url: URL(string: "http://127.0.0.1:\(port)/_stcore/health")!)
        request.timeoutInterval = 2
        URLSession.shared.dataTask(with: request) { [weak self] _, response, _ in
            DispatchQueue.main.async {
                guard let self = self, self.server === process else { return }
                if (response as? HTTPURLResponse)?.statusCode == 200 {
                    self.web.load(URLRequest(url: URL(string: "http://127.0.0.1:\(self.port)/")!))
                } else {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                        self.waitUntilReady(process)
                    }
                }
            }
        }.resume()
    }

    private func showFailure() {
        web.isHidden = true
        spinner.isHidden = true
        status.stringValue = "Scout stopped unexpectedly. Choose Scout > Restart Scout to try again."
        let alert = NSAlert()
        alert.messageText = "Scout stopped unexpectedly"
        alert.informativeText = "Restart it, or open the log to see what went wrong."
        alert.addButton(withTitle: "Restart")
        alert.addButton(withTitle: "Show Log")
        alert.beginSheetModal(for: window) { [weak self] answer in
            guard let self = self else { return }
            if answer == .alertFirstButtonReturn {
                self.startServer()
            } else {
                self.showLog()
            }
        }
    }

    // MARK: Menu

    private func buildMenu() {
        let main = NSMenu()
        func menu(_ title: String) -> NSMenu {
            let item = NSMenuItem()
            let sub = NSMenu(title: title)
            item.submenu = sub
            main.addItem(item)
            return sub
        }

        let app = menu("Scout")
        app.addItem(
            withTitle: "About Scout",
            action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        app.addItem(.separator())
        app.addItem(withTitle: "API Keys…", action: #selector(editKeys), keyEquivalent: ",")
        app.addItem(withTitle: "Show Scout's Files", action: #selector(showFiles), keyEquivalent: "")
        app.addItem(withTitle: "Show Log", action: #selector(showLog), keyEquivalent: "")
        app.addItem(withTitle: "Restart Scout", action: #selector(restart), keyEquivalent: "")
        app.addItem(.separator())
        app.addItem(withTitle: "Hide Scout", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        app.addItem(withTitle: "Quit Scout", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        let edit = menu("Edit")
        edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        edit.addItem(.separator())
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")

        let view = menu("View")
        view.addItem(withTitle: "Reload", action: #selector(reload), keyEquivalent: "r")
        view.addItem(withTitle: "Actual Size", action: #selector(zoomReset), keyEquivalent: "0")
        view.addItem(withTitle: "Zoom In", action: #selector(zoomIn), keyEquivalent: "+")
        view.addItem(withTitle: "Zoom Out", action: #selector(zoomOut), keyEquivalent: "-")

        let windows = menu("Window")
        windows.addItem(withTitle: "Minimize", action: #selector(NSWindow.miniaturize(_:)), keyEquivalent: "m")
        windows.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        NSApp.mainMenu = main
        NSApp.windowsMenu = windows
    }

    @objc private func reload() { web.reload() }
    @objc private func zoomIn() { web.pageZoom = min(web.pageZoom + 0.1, 2) }
    @objc private func zoomOut() { web.pageZoom = max(web.pageZoom - 0.1, 0.5) }
    @objc private func zoomReset() { web.pageZoom = 1 }
    @objc private func showFiles() { NSWorkspace.shared.open(workspace) }
    @objc private func showLog() { NSWorkspace.shared.open(logFile) }

    @objc private func restart() {
        stopServer()
        startServer()
    }

    // MARK: API keys

    private let keys = [
        ("ANTHROPIC_API_KEY", "Anthropic (AI scoring and memos)"),
        ("X_BEARER_TOKEN", "X API (paid X sourcing)"),
        ("GITHUB_TOKEN", "GitHub (faster GitHub sourcing)"),
    ]

    @objc private func editKeys() {
        guard window.attachedSheet == nil else { return }
        guard let text = try? String(contentsOf: envFile, encoding: .utf8) else {
            NSSound.beep()  // first launch is still creating the file
            return
        }
        var lines = text.components(separatedBy: "\n")
        var fields: [NSSecureTextField] = []
        var rows: [NSView] = []
        for (name, label) in keys {
            let field = NSSecureTextField(string: "")
            field.placeholderString = "Not set"
            if let line = lines.last(where: { $0.hasPrefix(name + "=") }) {
                field.stringValue = String(line.dropFirst(name.count + 1))
            }
            field.widthAnchor.constraint(equalToConstant: 340).isActive = true
            fields.append(field)
            rows += [NSTextField(labelWithString: label), field]
        }
        let stack = NSStackView(views: rows)
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.frame = NSRect(origin: .zero, size: stack.fittingSize)

        let alert = NSAlert()
        alert.messageText = "API keys"
        alert.informativeText =
            "All optional. They are stored only on this Mac. Scout restarts when you save."
        alert.accessoryView = stack
        alert.addButton(withTitle: "Save")
        alert.addButton(withTitle: "Cancel")
        alert.window.initialFirstResponder = fields[0]
        alert.beginSheetModal(for: window) { [weak self] answer in
            guard let self = self, answer == .alertFirstButtonReturn else { return }
            for ((name, _), field) in zip(self.keys, fields) {
                let value = field.stringValue.components(separatedBy: .whitespacesAndNewlines).joined()
                let line = "\(name)=\(value)"
                if let at = lines.lastIndex(where: { $0.hasPrefix(name + "=") }) {
                    lines[at] = line
                } else if !value.isEmpty {
                    lines.append(line)
                }
            }
            do {
                try lines.joined(separator: "\n").write(to: self.envFile, atomically: true, encoding: .utf8)
                try FileManager.default.setAttributes(
                    [.posixPermissions: 0o600], ofItemAtPath: self.envFile.path)
                self.restart()
            } catch {
                DispatchQueue.main.async { NSAlert(error: error).runModal() }
            }
        }
    }

    // MARK: Web view

    private func isScout(_ url: URL) -> Bool {
        url.host == "127.0.0.1" && url.port == Int(port)
    }

    private func openOutside(_ url: URL) {
        if ["http", "https", "mailto"].contains(url.scheme ?? "") { NSWorkspace.shared.open(url) }
    }

    func webView(_ view: WKWebView, didFinish navigation: WKNavigation!) {
        spinner.isHidden = true
        status.stringValue = ""
        web.isHidden = false
        window.makeFirstResponder(web)
    }

    /// macOS can discard a background page's process; bring it back.
    func webViewWebContentProcessDidTerminate(_ view: WKWebView) { view.reload() }

    func webView(
        _ view: WKWebView, decidePolicyFor action: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        if action.shouldPerformDownload { return decisionHandler(.download) }
        if let url = action.request.url, action.targetFrame?.isMainFrame == true,
            ["http", "https", "mailto"].contains(url.scheme ?? ""), !isScout(url)
        {
            openOutside(url)
            return decisionHandler(.cancel)
        }
        decisionHandler(.allow)
    }

    func webView(
        _ view: WKWebView, decidePolicyFor response: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        decisionHandler(response.canShowMIMEType ? .allow : .download)
    }

    /// Links that ask for a new tab: Scout's own stay here, the rest go to the browser.
    func webView(
        _ view: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
        for action: WKNavigationAction, windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        if let url = action.request.url {
            if isScout(url) { view.load(action.request) } else { openOutside(url) }
        }
        return nil
    }

    func webView(
        _ view: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
        initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void
    ) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.beginSheetModal(for: window) { completionHandler($0 == .OK ? panel.urls : nil) }
    }

    // MARK: Downloads (CSV, Markdown and PDF exports)

    func webView(_ view: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ view: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(
        _ download: WKDownload, decideDestinationUsing response: URLResponse,
        suggestedFilename: String, completionHandler: @escaping (URL?) -> Void
    ) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = suggestedFilename
        panel.beginSheetModal(for: window) { [weak self] answer in
            guard answer == .OK, let url = panel.url else { return completionHandler(nil) }
            // WebKit refuses to write over a file; the panel already asked.
            try? FileManager.default.removeItem(at: url)
            self?.downloads[ObjectIdentifier(download)] = url
            completionHandler(url)
        }
    }

    func downloadDidFinish(_ download: WKDownload) {
        if let url = downloads.removeValue(forKey: ObjectIdentifier(download)) {
            NSWorkspace.shared.activateFileViewerSelecting([url])
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        // Cancelling the save panel also lands here, with no destination set.
        if downloads.removeValue(forKey: ObjectIdentifier(download)) != nil {
            NSAlert(error: error).runModal()
        }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
