// 选片台的外壳：一个窗口，里面是本机的选片网页。启动时带起 cull.py，退出时一起关掉。
import Cocoa
import WebKit

let support = NSHomeDirectory() + "/Library/Application Support/选片台"
let venvPython = support + "/venv/bin/python"
let port = 8765

/// 从别的窗口切回来时，第一下点击就生效
final class Web: WKWebView { override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true } }

final class App: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandlerWithReply {
    var window: NSWindow!, web: WKWebView!, server: Process?, url: URL?, quitting = false
    let input = Pipe()

    func applicationDidFinishLaunching(_ n: Notification) {
        menu()
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1440, height: 900),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "选片台"
        window.appearance = NSAppearance(named: .darkAqua)
        window.titlebarAppearsTransparent = true
        window.backgroundColor = NSColor(white: 0.078, alpha: 1)
        window.minSize = NSSize(width: 760, height: 520)
        window.isReleasedWhenClosed = false
        let conf = WKWebViewConfiguration()
        conf.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "pick")
        web = Web(frame: .zero, configuration: conf)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.underPageBackgroundColor = window.backgroundColor
        window.contentView = web
        window.center()
        window.setFrameAutosaveName("main")
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        say("正在打开…")
        DispatchQueue.global().async { self.prepare() }
    }

    func say(_ t: String) {
        let s = t.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
        web.loadHTMLString("<body style='background:#141414;color:#9c9ca1;font:16px -apple-system;display:grid;place-items:center;height:95vh;text-align:center;white-space:pre-line'>\(s)</body>", baseURL: nil)
    }

    func run(_ path: String, _ args: [String]) -> Bool {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: path)
        p.arguments = args
        p.environment = env()
        do { try p.run() } catch { return false }
        p.waitUntilExit()
        return p.terminationStatus == 0
    }

    func env() -> [String: String] {
        var e = ProcessInfo.processInfo.environment
        e["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        e["PYTHONIOENCODING"] = "utf-8"
        return e
    }

    /// 第一次运行：建 Python 环境（和 选片台.command 用同一个）
    func prepare() {
        let fm = FileManager.default
        if !fm.isExecutableFile(atPath: venvPython) {
            DispatchQueue.main.async { self.say("第一次打开，正在准备，大约一分钟…") }
            let base = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"].first { fm.isExecutableFile(atPath: $0) }
            try? fm.createDirectory(atPath: support, withIntermediateDirectories: true)
            guard let py = base, run(py, ["-m", "venv", support + "/venv"]),
                  run(venvPython, ["-m", "pip", "install", "-q", "pillow", "numpy"]) else {
                try? fm.removeItem(atPath: support + "/venv")
                DispatchQueue.main.async { self.say("没准备好。检查网络后重新打开选片台。") }
                return
            }
        }
        DispatchQueue.main.async { self.start() }
    }

    func start() {
        let p = Process(), out = Pipe()
        p.executableURL = URL(fileURLWithPath: venvPython)
        p.arguments = ["-B", "-u", Bundle.main.resourcePath! + "/cull/cull.py", "app", "--port", String(port)]
        p.environment = env()
        p.standardInput = input
        p.standardOutput = out
        p.standardError = out
        var log = ""
        out.fileHandleForReading.readabilityHandler = { h in
            guard let s = String(data: h.availableData, encoding: .utf8), !s.isEmpty else { return }
            DispatchQueue.main.async {
                log = String((log + s).suffix(1500))
                if self.url == nil, let r = log.range(of: #"http://127\.0\.0\.1:\d+/"#, options: .regularExpression) {
                    self.url = URL(string: String(log[r]))
                    self.wait(tries: 40)
                }
            }
        }
        p.terminationHandler = { _ in DispatchQueue.main.async { if !self.quitting { self.say("选片台停了。关掉重新打开。\n\n" + String(log.suffix(400))) } } }
        do { try p.run(); server = p } catch { say("打不开：\(error.localizedDescription)") }
    }

    func wait(tries: Int) {
        guard let u = url else { return }
        URLSession.shared.dataTask(with: u) { _, r, _ in
            DispatchQueue.main.async {
                if r != nil { self.web.load(URLRequest(url: u)) }
                else if tries > 0 { DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) { self.wait(tries: tries - 1) } }
            }
        }.resume()
    }

    // 只在窗口里打开自己的网页，别的链接交给浏览器
    func webView(_ w: WKWebView, decidePolicyFor a: WKNavigationAction, decisionHandler done: @escaping (WKNavigationActionPolicy) -> Void) {
        if let u = a.request.url, let h = u.host, h != "127.0.0.1" { NSWorkspace.shared.open(u); return done(.cancel) }
        done(.allow)
    }

    /// 网页里点「更换…」：打开系统的选文件夹窗口，把选中的路径还给网页（取消 = null）
    func userContentController(_ c: WKUserContentController, didReceive m: WKScriptMessage, replyHandler done: @escaping (Any?, String?) -> Void) {
        guard m.frameInfo.isMainFrame, m.frameInfo.securityOrigin.host == "127.0.0.1", let b = m.body as? [String: String] else { return done(nil, "不支持") }
        let p = NSOpenPanel()
        p.canChooseFiles = false
        p.canChooseDirectories = true
        p.canCreateDirectories = true
        p.message = b["title"] ?? ""
        p.prompt = "选这里"
        var start = URL(fileURLWithPath: b["start"] ?? NSHomeDirectory())
        while !FileManager.default.fileExists(atPath: start.path), start.path != "/" { start.deleteLastPathComponent() }
        p.directoryURL = start
        p.beginSheetModal(for: window) { r in done(r == .OK ? p.url!.path : NSNull(), nil) }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ a: NSApplication) -> Bool { true }

    /// 正在备份时先问一句；没存完的选择等它存完
    func applicationShouldTerminate(_ a: NSApplication) -> NSApplication.TerminateReply {
        guard let u = url, server?.isRunning == true else { return .terminateNow }
        var r = URLRequest(url: u.appendingPathComponent("api/apply"))
        r.timeoutInterval = 2
        URLSession.shared.dataTask(with: r) { d, _, _ in
            let busy = d.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }?["running"] as? Bool ?? false
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                var go = true
                if busy {
                    self.window.makeKeyAndOrderFront(nil)
                    let al = NSAlert()
                    al.messageText = "还在复制照片，要退出吗？"
                    al.informativeText = "已经复制的不会丢，下次打开再点一次会接着做。"
                    al.addButton(withTitle: "继续复制")
                    al.addButton(withTitle: "退出")
                    go = al.runModal() == .alertSecondButtonReturn
                }
                self.quitting = go
                NSApp.reply(toApplicationShouldTerminate: go)
            }
        }.resume()
        return .terminateLater
    }

    func applicationWillTerminate(_ n: Notification) {
        quitting = true
        try? input.fileHandleForWriting.close()
        server?.terminate()
    }

    func applicationShouldHandleReopen(_ a: NSApplication, hasVisibleWindows v: Bool) -> Bool { window.makeKeyAndOrderFront(nil); return true }
    @objc func home() { if let u = url { web.load(URLRequest(url: u.appendingPathComponent("home"))) } }
    @objc func reload() { web.reload() }

    func menu() {
        let bar = NSMenu()
        func add(_ title: String, _ items: [(String, Selector?, String)]) {
            let i = NSMenuItem(), m = NSMenu(title: title)
            for (t, s, k) in items { m.addItem(t == "-" ? .separator() : NSMenuItem(title: t, action: s, keyEquivalent: k)) }
            i.submenu = m
            bar.addItem(i)
        }
        add("选片台", [("隐藏选片台", #selector(NSApplication.hide(_:)), "h"), ("-", nil, ""), ("退出选片台", #selector(NSApplication.terminate(_:)), "q")])
        add("编辑", [("剪切", #selector(NSText.cut(_:)), "x"), ("拷贝", #selector(NSText.copy(_:)), "c"),
                    ("粘贴", #selector(NSText.paste(_:)), "v"), ("全选", #selector(NSText.selectAll(_:)), "a")])
        add("显示", [("首页", #selector(home), "1"), ("重新载入", #selector(reload), "r"), ("-", nil, ""),
                    ("进入全屏幕", #selector(NSWindow.toggleFullScreen(_:)), "f")])
        add("窗口", [("最小化", #selector(NSWindow.performMiniaturize(_:)), "m"), ("关闭", #selector(NSWindow.performClose(_:)), "w")])
        NSApp.mainMenu = bar
    }
}

signal(SIGPIPE, SIG_IGN)
let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
