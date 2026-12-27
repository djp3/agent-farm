import AppKit
import Sparkle
import SwiftTerm

/// Colors and font for the terminal view. Textual paints every cell itself, so the
/// native colors only show before the monitor starts and in the exit message.
enum Theme {
    static let background = NSColor(srgbRed: 0.07, green: 0.07, blue: 0.08, alpha: 1)
    static let foreground = NSColor(srgbRed: 0.85, green: 0.86, blue: 0.88, alpha: 1)
    static let defaultFontSize: CGFloat = 13

    /// The chosen font if it is installed, else SF Mono, Menlo, or the system monospace.
    static func font(named name: String?, size: CGFloat) -> NSFont {
        if let name, let f = NSFont(name: name, size: size) { return f }
        for fallback in ["SFMono-Regular", "Menlo-Regular"] {
            if let f = NSFont(name: fallback, size: size) { return f }
        }
        return NSFont.monospacedSystemFont(ofSize: size, weight: .regular)
    }
}

/// The terminal view, taking the click that brings the window forward as a click too. AppKit
/// spends the first click on a window in the background on activating it, so picking a row
/// in agent-farm from another app took two clicks; now the monitor gets that first one.
///
/// It also shows the pointer the monitor asks for. Textual sends OSC 22 with a CSS pointer
/// name for the widget under the mouse (the resize arrows over the column divider), and
/// SwiftTerm on its own keeps the I-beam everywhere.
final class FirstClickTerminalView: LocalProcessTerminalView {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    /// With Metal, the text is drawn in a view that lies on top of this one. The mouse would land
    /// there, on a view that leaves the first click to AppKit; it is meant for this one.
    override func hitTest(_ point: NSPoint) -> NSView? {
        let hit = super.hitTest(point)
        return hit?.layer is CAMetalLayer ? self : hit
    }

    /// The names the monitor can ask for that have a cursor of their own; any other name,
    /// "default" among them, is the I-beam.
    private static let pointers: [String: NSCursor] = [
        "ew-resize": .resizeLeftRight, "col-resize": .resizeLeftRight,
        "ns-resize": .resizeUpDown, "row-resize": .resizeUpDown,
        "pointer": .pointingHand,
    ]
    private var pointer: NSCursor = .iBeam
    private var pointerRequests: TerminalOscObservation?

    /// Starts showing the pointers the monitor asks for. SwiftTerm hands over each OSC
    /// sequence on a queue of its own, so the pointer changes on the main thread.
    func followPointerRequests() {
        _ = Self.ownPointerMethods
        pointerRequests = observeOscEvents { [weak self] event in
            guard event.code == 22 else { return }
            let name = String(decoding: event.payload, as: UTF8.self)
            DispatchQueue.main.async { self?.showPointer(named: name) }
        }
    }

    func showPointer(named name: String) {
        let wanted = Self.pointers[name] ?? .iBeam
        guard wanted != pointer else { return }
        pointer = wanted
        window?.invalidateCursorRects(for: self)
        wanted.set()
    }

    /// SwiftTerm's cursorUpdate(with:) and resetCursorRects() put the I-beam back on every
    /// mouse move, and Swift won't let a class outside SwiftTerm override them: they are
    /// public, not open. They are Objective-C methods, though, so this class adds its own
    /// at run time, once. SwiftTerm's class keeps its versions.
    private static let ownPointerMethods: Void = {
        let update: @convention(block) (FirstClickTerminalView, NSEvent) -> Void = { view, _ in
            if NSCursor.current != view.pointer { view.pointer.set() }
        }
        let rects: @convention(block) (FirstClickTerminalView) -> Void = { view in
            view.addCursorRect(view.bounds, cursor: view.pointer)
        }
        class_addMethod(FirstClickTerminalView.self, #selector(NSView.cursorUpdate(with:)),
                        imp_implementationWithBlock(update), "v@:@")
        class_addMethod(FirstClickTerminalView.self, #selector(NSView.resetCursorRects),
                        imp_implementationWithBlock(rects), "v@:")
    }()
}

/// Hosts the Python TUI (agent-farm-core, a PyInstaller build of main.py) inside a
/// SwiftTerm view and wires Sparkle for updates. Everything the monitor does still
/// happens in Python; this file only provides the window, the pty and the menus.
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, LocalProcessTerminalViewDelegate {
    /// The bundle's release number ("0.2.31"), cleaned the way apppaths.app_version cleans
    /// AGENT_FARM_VERSION (surrounding whitespace and one leading "v" dropped); nil without one.
    /// The monitor gets it as AGENT_FARM_VERSION.
    private static let version: String? = {
        let raw = ((Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let v = raw.hasPrefix("v") ? String(raw.dropFirst()) : raw
        return v.isEmpty ? nil : v
    }()
    /// Shown until the monitor sets its own title and whenever it stops: the same text as
    /// main.WINDOW_TITLE, which tests/test_window_title.py checks against this line.
    private let defaultTitle = AppDelegate.version.map { "🌾 agent-farm v\($0)" } ?? "🌾 agent-farm"
    private var window: NSWindow!
    /// Draws the window's title in the middle of its bar. Held as long as the window: it
    /// watches window.title, and dropping it would stop the bar following the title.
    private var centeredTitle: CenteredTitle?
    private var terminal: LocalProcessTerminalView!
    private var updater: SPUStandardUpdaterController?
    private var coreRunning = false
    /// Set by Restart Monitor; consumed when the old process has actually gone away.
    private var restartRequested = false
    /// The monitor is up and reads its keys: from when it sets its title until it clears it.
    private var coreListening = false
    /// What the monitor was last told of its window (tellSight). It starts out taking it that
    /// the window can be seen.
    private var toldInSight = true

    private let defaults = UserDefaults.standard
    private var fontSize: CGFloat {
        get { let v = defaults.double(forKey: "fontSize"); return v > 0 ? CGFloat(v) : Theme.defaultFontSize }
        set { defaults.set(Double(newValue), forKey: "fontSize") }
    }
    private var fontName: String? {
        get { defaults.string(forKey: "fontName") }
        set { defaults.set(newValue, forKey: "fontName") }
    }
    /// SwiftTerm's font smoothing (on = standard macOS rendering, off = thin strokes like iTerm2's setting).
    private var fontSmoothing: Bool {
        get { defaults.object(forKey: "fontSmoothing") as? Bool ?? true }
        set { defaults.set(newValue, forKey: "fontSmoothing") }
    }
    private var currentFont: NSFont { Theme.font(named: fontName, size: fontSize) }
    private weak var fontMenu: NSMenu?

    static let logDir = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Logs/agent-farm")
    static let dataDir = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/agent-farm")

    // MARK: - lifecycle

    func applicationDidFinishLaunching(_ note: Notification) {
        setupUpdater()
        buildMenus()
        makeWindow()
        startCore()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    /// Closing the monitor's window quits the app, whatever else is open. With one window that
    /// was applicationShouldTerminateAfterLastWindowClosed's doing. Sparkle's update window is
    /// a window too: with it open the app stayed in the Dock, with nothing left to show.
    func windowWillClose(_ note: Notification) {
        guard (note.object as? NSWindow) === window else { return }
        DispatchQueue.main.async { NSApp.terminate(nil) }
    }

    func applicationWillTerminate(_ note: Notification) {
        if coreRunning { terminal.terminate() }
    }

    /// Only a copy that carries a feed updates itself, and only a release does. A `swift run`
    /// has no Info.plist at all, and scripts/build_app.sh leaves the feed out of any build that
    /// is not a release. With it, a build made from a branch would poll the releases, and where
    /// automatic installs are on (a preference kept by bundle id, so shared with the installed
    /// copy) it would be replaced by the published app as it quit.
    private var updatesItself: Bool { Bundle.main.object(forInfoDictionaryKey: "SUFeedURL") != nil }

    private func setupUpdater() {
        guard updatesItself else { return }
        updater = SPUStandardUpdaterController(startingUpdater: true, updaterDelegate: nil, userDriverDelegate: nil)
    }

    private func makeWindow() {
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1100, height: 720),
                         styleMask: [.titled, .closable, .miniaturizable, .resizable],
                         backing: .buffered, defer: false)
        w.title = defaultTitle
        centeredTitle = CenteredTitle(in: w)     // built for macOS 27, the system's title sits at the left
        w.minSize = NSSize(width: 520, height: 260)
        w.tabbingMode = .disallowed
        w.backgroundColor = Theme.background
        w.delegate = self
        // AppKit frees a closed window by default, while this object goes on holding it: a
        // title that arrives after the close would be written to freed memory.
        w.isReleasedWhenClosed = false
        w.center()
        w.setFrameAutosaveName("agent-farm.main")

        let t = FirstClickTerminalView(frame: w.contentView!.bounds)
        t.autoresizingMask = [.width, .height]
        t.processDelegate = self
        t.nativeBackgroundColor = Theme.background
        t.nativeForegroundColor = Theme.foreground
        t.font = currentFont
        t.fontSmoothing = fontSmoothing
        t.followPointerRequests()
        w.contentView?.addSubview(t)
        drawWithMetal(t)
        terminal = t
        window = w

        w.makeKeyAndOrderFront(nil)
        w.makeFirstResponder(t)
        NSApp.activate(ignoringOtherApps: true)
    }

    /// Has the GPU draw the text, which takes the window about half the CPU. SwiftTerm draws
    /// without it unless asked, and goes on doing so where Metal cannot start.
    private func drawWithMetal(_ view: LocalProcessTerminalView, afresh: Bool = false) {
        do {
            if afresh { try view.setUseMetal(false) }
            try view.setUseMetal(true)
        } catch {
            NSLog("agent-farm: Metal could not start: \(error)")
        }
    }

    /// The window has gone out of everyone's sight, or come back.
    func windowDidChangeOcclusionState(_ note: Notification) { tellSight() }

    /// Tells the monitor when nobody can see its window: minimized, hidden, wholly behind others,
    /// on another desktop, or on a screen that is off. It draws nothing then, and goes on reading
    /// the sessions. SwiftTerm goes by the same state and stops painting, but the monitor cannot
    /// know that by itself. It is told with a key that no keyboard has, F34 or F35 as a terminal
    /// sends it (main.OUT_OF_SIGHT, main.IN_SIGHT).
    private func tellSight() {
        let inSight = window.occlusionState.contains(.visible)
        guard coreListening, inSight != toldInSight else { return }
        toldInSight = inSight
        terminal.process.send(data: Array((inSight ? "\u{1b}[57398u" : "\u{1b}[57397u").utf8)[...])
    }

    // MARK: - the Python core

    /// True for `swift run` during development: an executable with no Info.plist, so no bundle
    /// id. Every assembled bundle has one, a local build as much as a release, though only a
    /// release carries the update feed (updatesItself): what the app runs is not to be chosen
    /// by the environment of a copy that was signed.
    private var isDevelopmentRun: Bool {
        Bundle.main.bundleIdentifier == nil
    }

    private func coreExecutable() -> String? {
        // AGENT_FARM_CORE lets a `swift run` during development point at any executable.
        // A release build ignores it: the environment must not choose what the signed app runs.
        if isDevelopmentRun, let p = ProcessInfo.processInfo.environment["AGENT_FARM_CORE"], !p.isEmpty {
            return p
        }
        guard let res = Bundle.main.resourceURL else { return nil }
        let p = res.appendingPathComponent("agent-farm-core/agent-farm-core").path
        return FileManager.default.isExecutableFile(atPath: p) ? p : nil
    }

    private func childEnvironment() -> [String] {
        // TERM, COLORTERM=truecolor (Textual needs it for 24-bit color), LANG, HOME, USER...
        var env = Terminal.getEnvironmentVariables(termName: "xterm-256color", trueColor: true)
        // The monitor runs it2, ps, open and git by absolute path (git is located through
        // brew or xcode-select), so the child only needs the PATH it was launched with.
        env.append("PATH=" + (ProcessInfo.processInfo.environment["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"))
        env.append("TERM_PROGRAM=agent-farm")
        if let v = AppDelegate.version {
            env.append("AGENT_FARM_VERSION=\(v)")
        }
        // Which grange to report to may be named for one run (settings.py). It is handed on as
        // it came: the monitor takes it only if it is an address, a port, or both.
        if let grange = ProcessInfo.processInfo.environment["AGENT_FARM_GRANGE"], !grange.isEmpty {
            env.append("AGENT_FARM_GRANGE=\(grange)")
        }
        return env
    }

    private func startCore() {
        guard let exe = coreExecutable() else {
            terminal.feed(text: "\r\n  agent-farm-core was not found inside the app bundle.\r\n")
            return
        }
        terminal.feed(text: "\u{1b}[2J\u{1b}[H")
        coreRunning = true
        toldInSight = true
        terminal.startProcess(executable: exe, args: [], environment: childEnvironment(), execName: "agent-farm-core")
    }

    @objc func restartCore(_ sender: Any?) {
        guard coreRunning else { startCore(); return }
        // Only stop it here. The monitor exits cleanly on SIGTERM, and SwiftTerm ignores a
        // new startProcess until the old session has wound down, so the relaunch happens in
        // processTerminated once that is true.
        restartRequested = true
        terminal.terminate()
    }

    // MARK: - LocalProcessTerminalViewDelegate

    func sizeChanged(source: LocalProcessTerminalView, newCols: Int, newRows: Int) {}

    func setTerminalTitle(source: LocalProcessTerminalView, title: String) {
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.window.title = title.isEmpty ? self.defaultTitle : title
            // One that was started while its window was out of sight is told so now: nothing
            // will change to tell it later.
            self.coreListening = self.coreRunning && !title.isEmpty
            self.tellSight()
        }
    }

    func hostCurrentDirectoryUpdate(source: TerminalView, directory: String?) {}

    func processTerminated(source: TerminalView, exitCode: Int32?) {
        coreRunning = false
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.coreListening = false
            (self.terminal as? FirstClickTerminalView)?.showPointer(named: "default")   // no one left to ask
            // The monitor clears its title only on a clean quit; after a crash its last title
            // (chickens for sessions it no longer watches) would stay in the Dock and switcher.
            // Queued after any title it set, so this is the last word until a new one starts.
            self.window.title = self.defaultTitle
            if self.restartRequested {       // Restart Monitor: the clean exit was ours
                self.restartRequested = false
                self.startCore()
                return
            }
            if exitCode == 0 {               // the user pressed q inside the monitor
                NSApp.terminate(nil)
                return
            }
            let code = exitCode.map(String.init) ?? "?"
            let log = Self.logDir.appendingPathComponent("agent-farm.log").path
            self.terminal.feed(text: "\r\n\u{1b}[31m  agent-farm-core exited with code \(code)\u{1b}[0m\r\n"
                               + "  details: \(log)\r\n  \u{2318}R restarts the monitor, \u{2318}Q quits.\r\n")
        }
    }

    // MARK: - menus

    private func buildMenus() {
        let bar = NSMenu()

        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "About agent-farm",
                        action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        // With no updater (a `swift run`, a local build) the item has no target and stays greyed out.
        let check = NSMenuItem(title: "Check for Updates…",
                               action: #selector(SPUStandardUpdaterController.checkForUpdates(_:)), keyEquivalent: "")
        check.target = updater
        appMenu.addItem(check)
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Hide agent-farm", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let hideOthers = appMenu.addItem(withTitle: "Hide Others",
                                         action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        hideOthers.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(withTitle: "Show All", action: #selector(NSApplication.unhideAllApplications(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit agent-farm", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        bar.addItem(item("agent-farm", appMenu))

        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        bar.addItem(item("Edit", edit))

        let view = NSMenu(title: "View")
        view.addItem(withTitle: "Bigger Text", action: #selector(biggerText(_:)), keyEquivalent: "+")
        view.addItem(withTitle: "Smaller Text", action: #selector(smallerText(_:)), keyEquivalent: "-")
        view.addItem(withTitle: "Default Text Size", action: #selector(resetText(_:)), keyEquivalent: "0")
        view.addItem(.separator())
        view.addItem(item("Font", buildFontMenu()))
        let smoothing = view.addItem(withTitle: "Font Smoothing", action: #selector(toggleSmoothing(_:)), keyEquivalent: "")
        smoothing.state = fontSmoothing ? .on : .off
        bar.addItem(item("View", view))

        let monitor = NSMenu(title: "Monitor")
        monitor.addItem(withTitle: "Restart Monitor", action: #selector(restartCore(_:)), keyEquivalent: "r")
        monitor.addItem(.separator())
        monitor.addItem(withTitle: "Open Log Folder", action: #selector(openLogs(_:)), keyEquivalent: "")
        monitor.addItem(withTitle: "Reveal Settings File", action: #selector(revealSettings(_:)), keyEquivalent: "")
        bar.addItem(item("Monitor", monitor))

        let win = NSMenu(title: "Window")
        win.addItem(withTitle: "Minimize", action: #selector(NSWindow.miniaturize(_:)), keyEquivalent: "m")
        win.addItem(withTitle: "Zoom", action: #selector(NSWindow.zoom(_:)), keyEquivalent: "")
        bar.addItem(item("Window", win))
        NSApp.windowsMenu = win

        let help = NSMenu(title: "Help")
        help.addItem(withTitle: "agent-farm on GitHub", action: #selector(openGitHub(_:)), keyEquivalent: "")
        bar.addItem(item("Help", help))
        NSApp.helpMenu = help

        NSApp.mainMenu = bar
    }

    private func item(_ title: String, _ menu: NSMenu) -> NSMenuItem {
        let i = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        i.submenu = menu
        return i
    }

    /// Every fixed-pitch family installed on this Mac, the current one checked.
    private func buildFontMenu() -> NSMenu {
        let menu = NSMenu(title: "Font")
        let manager = NSFontManager.shared
        let current = currentFont.familyName
        for family in manager.availableFontFamilies.sorted() {
            guard let f = manager.font(withFamily: family, traits: [], weight: 5, size: 13), f.isFixedPitch else { continue }
            let entry = NSMenuItem(title: family, action: #selector(chooseFont(_:)), keyEquivalent: "")
            entry.representedObject = f.fontName
            entry.state = family == current ? .on : .off
            menu.addItem(entry)
        }
        fontMenu = menu
        return menu
    }

    @objc func chooseFont(_ sender: NSMenuItem) {
        guard let name = sender.representedObject as? String else { return }
        fontName = name
        terminal.font = currentFont
        fontMenu?.items.forEach { $0.state = $0 === sender ? .on : .off }
    }

    @objc func toggleSmoothing(_ sender: NSMenuItem) {
        fontSmoothing.toggle()
        terminal.fontSmoothing = fontSmoothing
        // Metal keeps a picture of every glyph it has drawn, and files it by font and glyph alone.
        // Only a renderer started afresh draws them again with the smoothing there is now.
        if terminal.isUsingMetalRenderer { drawWithMetal(terminal, afresh: true) }
        terminal.needsDisplay = true
        sender.state = fontSmoothing ? .on : .off
    }

    @objc func biggerText(_ sender: Any?) { setFontSize(fontSize + 1) }
    @objc func smallerText(_ sender: Any?) { setFontSize(max(8, fontSize - 1)) }
    @objc func resetText(_ sender: Any?) { setFontSize(Theme.defaultFontSize) }

    private func setFontSize(_ size: CGFloat) {
        fontSize = size
        terminal.font = currentFont   // SwiftTerm resizes the pty; Textual reflows
    }

    @objc func openLogs(_ sender: Any?) {
        try? FileManager.default.createDirectory(at: Self.logDir, withIntermediateDirectories: true)
        NSWorkspace.shared.open(Self.logDir)
    }

    @objc func revealSettings(_ sender: Any?) {
        try? FileManager.default.createDirectory(at: Self.dataDir, withIntermediateDirectories: true)
        let file = Self.dataDir.appendingPathComponent("settings.json")
        if FileManager.default.fileExists(atPath: file.path) {
            NSWorkspace.shared.activateFileViewerSelecting([file])
        } else {
            NSWorkspace.shared.open(Self.dataDir)
        }
    }

    @objc func openGitHub(_ sender: Any?) {
        NSWorkspace.shared.open(URL(string: "https://github.com/djp3/agent-farm")!)
    }
}
