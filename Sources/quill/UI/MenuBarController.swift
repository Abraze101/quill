import AppKit

/// AppController supplies persisted preferences and the current meeting state.
/// Menu actions request changes; they never start capture or write settings here.
struct MenuBarOptions {
    var recordAutomatically = false
    var includeScreenVideo = false
    var meetingToSkip: String?
    var failedMeetingToRetry: String?
    var configurationEnabled = true
    var automationStatus: String?
    var stateOverride: String?
    var recordingActionTitle: String?
    var recordingActionEnabled: Bool?
    var pendingReviews = 0
    var reviewAvailable = false
    var transcriptionRetryEnabled = false
    var transcriptionRetryInFlight = false
    var processingTitle: String?
    var processingDetail = ""
    var processingNeedsAttention = false
}

/// A compact menu-bar entry point, backed by the floating recording control
/// and optional Dock icon when macOS has insufficient menu-bar space.
@MainActor
final class MenuBarController {
    enum Layout { case statusItem, application }
    let menu: NSMenu
    private(set) var statusItem: NSStatusItem?
    private var screenIDs: [UInt32] = []
    private var reconnectAfter: TimeInterval?
    private var nextRepairAllowed: TimeInterval = 0
    private var lastIndicator: (title: String, warning: Bool, recording: Bool, description: String)?
    private let showControls: NSMenuItem
    private let transcriptionLabel: NSMenuItem
    private let cancelTranscriptionItem: NSMenuItem
    private var currentTranscription: (session: String, reservation: UUID)?
    private var displayedTranscription: (session: String, reservation: UUID)?
    private let toggleItem: NSMenuItem
    private let pauseItem: NSMenuItem
    private let discardItem: NSMenuItem
    private let automaticItem: NSMenuItem
    private let screenVideoItem: NSMenuItem
    private let skipItem: NSMenuItem
    private let retryItem: NSMenuItem
    private let reviewItem: NSMenuItem
    private let transcriptionRetryItem: NSMenuItem
    private var options = MenuBarOptions()
    private var isRecording = false
    private var elapsed: String?
    private var statusSnapshot: RecordingStatusSnapshot?
    private let menuDelegate = RecordingMenuDelegate()
    private var menuIsTracking = false
    private var renderedStopID: String?
    private var renderedStopRevision: Int?
    private var renderedIsRecording = false
    private var renderedPaused = false
    private var renderedPauseEnabled = false
    private var renderedDiscardTarget: RecordingDiscardTarget?
    private var renderedSkipMeeting: String?
    private var renderedRetryMeeting: String?

    var onToggle: (() -> Void)?
    var onOpenFolder: (() -> Void)?
    var onQuit: (() -> Void)?
    var onAutomaticRecordingChange: ((Bool) -> Void)?
    var onIncludeScreenVideoChange: ((Bool) -> Void)?
    var onSkipMeeting: ((String) -> Void)?
    var onRetryMeeting: ((String) -> Void)?
    var onSettings: (() -> Void)?
    var onCheckForUpdates: (() -> Void)?
    var onReviewMeetings: (() -> Void)?
    var onRetryTranscriptions: (() -> Void)?
    var onCancelTranscription: ((String, UUID) -> Void)?
    var onShowControls: (() -> Void)?
    var onStopRecording: ((String, Int?) -> Void)?
    var onDiscardRecording: ((String, Int?) -> Void)?
    var confirmDiscard: (RecordingDiscardTarget) -> Bool = { $0.confirm() }
    var onPauseRecording: ((String, Int, Bool) -> Void)?

    init(menu: NSMenu = NSMenu(), layout: Layout = .statusItem) {
        self.menu = menu
        menu.autoenablesItems = false

        transcriptionLabel = NSMenuItem(title: "", action: nil, keyEquivalent: "")
        transcriptionLabel.isEnabled = false
        transcriptionLabel.isHidden = true

        cancelTranscriptionItem = NSMenuItem(title: "Cancel transcription", action: #selector(cancelTranscriptionClicked), keyEquivalent: "")
        cancelTranscriptionItem.toolTip = "Stop processing this meeting and keep its local files."
        cancelTranscriptionItem.isHidden = true
        cancelTranscriptionItem.isEnabled = false

        showControls = NSMenuItem(title: "Show recording controls", action: #selector(showControlsClicked), keyEquivalent: "")

        automaticItem = NSMenuItem(
            title: "Record automatically", action: #selector(automaticClicked), keyEquivalent: ""
        )
        automaticItem.toolTip = "Start recording when you join a supported meeting. Change screen video in Settings."

        screenVideoItem = NSMenuItem(
            title: "Include screen video", action: #selector(screenVideoClicked), keyEquivalent: ""
        )
        screenVideoItem.toolTip = "Choose the meeting window or display in Settings before recording."

        toggleItem = NSMenuItem(
            title: "Start recording",
            action: #selector(toggleClicked),
            keyEquivalent: "r"
        )

        pauseItem = NSMenuItem(title: "Pause recording", action: #selector(pauseClicked), keyEquivalent: "")
        pauseItem.isHidden = true
        pauseItem.isEnabled = false

        discardItem = NSMenuItem(title: "Discard recording…", action: #selector(discardClicked), keyEquivalent: "")

        skipItem = NSMenuItem(
            title: "Skip this meeting", action: #selector(skipClicked), keyEquivalent: ""
        )
        skipItem.isHidden = true
        skipItem.isEnabled = false
        skipItem.toolTip = "Skip automatic recording for this meeting until you leave."

        retryItem = NSMenuItem(title: "Retry this meeting", action: #selector(retryClicked), keyEquivalent: "")
        retryItem.isHidden = true
        retryItem.isEnabled = false
        retryItem.toolTip = "After correcting Settings, retry the failed automatic recording. It will stop when you leave."

        let openFolder = NSMenuItem(
            title: "Open recordings folder",
            action: #selector(openFolderClicked),
            keyEquivalent: "o"
        )

        reviewItem = NSMenuItem(title: "Review meetings…", action: #selector(reviewClicked), keyEquivalent: "")

        transcriptionRetryItem = NSMenuItem(title: "Retry unfinished transcriptions…",
                                           action: #selector(retryTranscriptionsClicked), keyEquivalent: "")
        transcriptionRetryItem.toolTip = "Check for unfinished local transcripts and retry eligible recordings."
        transcriptionRetryItem.isEnabled = false

        let settings = NSMenuItem(
            title: "Settings…", action: #selector(settingsClicked), keyEquivalent: ","
        )

        let about = NSMenuItem(title: "About Quill…", action: #selector(aboutClicked), keyEquivalent: "")
        let updates = NSMenuItem(title: "Check for Updates…", action: #selector(checkForUpdatesClicked), keyEquivalent: "")

        let quit = NSMenuItem(
            title: "Quit Quill",
            action: #selector(quitClicked),
            keyEquivalent: "q"
        )

        for item in [showControls, automaticItem, screenVideoItem, toggleItem, pauseItem, discardItem, skipItem, retryItem, openFolder, reviewItem, transcriptionRetryItem, cancelTranscriptionItem, settings, about, updates, quit] {
            item.target = self
        }

        if layout == .application {
            // Each presentation owns its items and captured recording identity.
            // Both receive the same callbacks and state from AppController.
            let sections: [(String, [NSMenuItem])] = [
                ("Quill", [about, updates, .separator(), settings, .separator(), quit]),
                ("Recording", [toggleItem, pauseItem, discardItem, showControls, skipItem, retryItem,
                               .separator(), automaticItem, screenVideoItem]),
                ("Meetings", [transcriptionLabel, cancelTranscriptionItem, reviewItem, openFolder, transcriptionRetryItem])
            ]
            for (title, items) in sections {
                let section = NSMenu(title: title)
                section.autoenablesItems = false
                for item in items { section.addItem(item) }
                let parent = NSMenuItem(title: title, action: nil, keyEquivalent: "")
                parent.submenu = section
                menu.addItem(parent)
                if title == "Recording" || title == "Meetings" { section.delegate = menuDelegate }
            }
        } else {
            for item in [toggleItem, pauseItem, discardItem, showControls, skipItem, retryItem, automaticItem,
                         .separator(), reviewItem, transcriptionLabel, cancelTranscriptionItem, openFolder,
                         .separator(), settings, updates, .separator(), quit] {
                menu.addItem(item)
            }
            menu.delegate = menuDelegate
            attachStatusItem()
            screenIDs = Self.currentScreens()
            NotificationCenter.default.addObserver(self, selector: #selector(screensChanged),
                name: NSApplication.didChangeScreenParametersNotification, object: nil)
        }
        menuDelegate.onWillOpen = { [weak self] in
            guard let self else { return }
            self.bindRecordingAction()
            self.bindTranscriptionAction()
            self.menuIsTracking = true
            self.refresh()
        }
        menuDelegate.onDidClose = { [weak self] in self?.menuIsTracking = false }

        refresh()
    }

    private func attachStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.autosaveName = "QuillRecordingStatus"
        item.menu = menu
        statusItem = item
        lastIndicator = nil
        guard let button = item.button else { return }
        let image = Self.featherImage() ?? NSImage(systemSymbolName: "mic", accessibilityDescription: nil)
        image?.isTemplate = true
        button.image = image
        button.font = .systemFont(ofSize: 11, weight: .semibold)
        button.imagePosition = .imageLeft
        button.setAccessibilityLabel("Quill recording controls")
    }

    private static func currentScreens() -> [UInt32] {
        NSScreen.screens.compactMap {
            ($0.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value
        }
    }

    @objc private func screensChanged() {
        let screens = Self.currentScreens()
        guard screens != screenIDs else { return }
        screenIDs = screens
        scheduleMenuReconnect()
    }

    // The menu host may be replaced independently of the recorder. Let
    // display changes settle before reconnecting the existing commands.
    func scheduleMenuReconnect(now: TimeInterval = ProcessInfo.processInfo.systemUptime) {
        guard statusItem != nil else { return }
        reconnectAfter = now + 2
    }

    func checkMenuConnection(now: TimeInterval = ProcessInfo.processInfo.systemUptime) {
        guard let item = statusItem, !menuIsTracking else { return }
        guard item.isVisible else { reconnectAfter = nil; return }
        if let deadline = reconnectAfter {
            guard now >= deadline else { return }
        } else {
            guard now >= nextRepairAllowed, item.menu !== menu || item.statusBar == nil
                    || item.button?.window == nil || item.button?.isEnabled != true else { return }
        }
        restoreMenuBarIcon(now: now)
    }

    func restoreMenuBarIcon(now: TimeInterval = ProcessInfo.processInfo.systemUptime) {
        guard let old = statusItem else { return }
        // Only the explicit Settings action can reach this branch. A host
        // that disappeared while tracking may never send menuDidClose.
        if menuIsTracking {
            menu.cancelTrackingWithoutAnimation()
            menuIsTracking = false
        }
        reconnectAfter = nil
        nextRepairAllowed = now + 60
        old.menu = nil
        NSStatusBar.system.removeStatusItem(old)
        attachStatusItem()
        statusItem?.isVisible = true
        refresh()
    }

    /// Reflect capture state in the compact REC marker and menu titles.
    func update(recording: Bool, elapsed: String?) {
        isRecording = recording
        self.elapsed = elapsed
        refresh()
    }

    func updateOptions(_ options: MenuBarOptions) {
        self.options = options
        refresh()
    }

    func updateStatus(_ snapshot: RecordingStatusSnapshot) {
        statusSnapshot = snapshot
        refresh()
    }

    private var captureIsOccupied: Bool {
        if isRecording || statusSnapshot?.stopEnabled == true { return true }
        switch statusSnapshot?.phase {
        case .starting, .recording, .pausing, .paused, .resuming, .stopping: return true
        default: return false
        }
    }

    private func bindRecordingAction() {
        renderedStopID = statusSnapshot?.sessionID
        renderedStopRevision = statusSnapshot?.actionRevision
        renderedIsRecording = captureIsOccupied
        renderedPaused = statusSnapshot?.phase == .paused
        renderedPauseEnabled = statusSnapshot?.canChangePause == true
        // The floating panel identifies the specific held review. Menu discard is for live capture.
        renderedDiscardTarget = statusSnapshot?.phase == .review ? nil : statusSnapshot?.discardTarget
        renderedSkipMeeting = options.meetingToSkip
        renderedRetryMeeting = options.failedMeetingToRetry
    }

    private func refresh() {
        if !menuIsTracking { bindRecordingAction() }
        let paused = statusSnapshot?.phase == .paused
        let changingPause = statusSnapshot?.phase == .pausing || statusSnapshot?.phase == .resuming
        let sessionActive = isRecording || paused || changingPause
        let recordingState = sessionActive
            ? "\(paused ? "Paused" : "Recording") · \(statusSnapshot?.elapsed ?? elapsed ?? "0:00")"
            : (options.automationStatus ?? "Ready") + (options.includeScreenVideo ? " · audio + screen" : " · audio only")
        let captureStatus = options.stateOverride ?? recordingState
        toggleItem.title = options.recordingActionTitle ?? (sessionActive ? "Stop recording"
            : options.includeScreenVideo ? "Start audio + screen" : "Start audio recording")
        toggleItem.isEnabled = options.recordingActionEnabled ?? options.configurationEnabled
        toggleItem.subtitle = options.stateOverride == toggleItem.title ? nil : options.stateOverride
        let phase = statusSnapshot?.phase ?? .idle
        showControls.isHidden = phase == .idle
        showControls.isEnabled = !showControls.isHidden
        showControls.title = phase == .review ? "Review saved recording…" : "Show recording controls"
        pauseItem.title = statusSnapshot?.phase == .pausing ? "Pausing recording…"
            : statusSnapshot?.phase == .resuming ? "Resuming recording…"
            : renderedPaused ? "Resume recording" : "Pause recording"
        pauseItem.isHidden = statusSnapshot?.phase != .recording && !paused && !changingPause
        pauseItem.isEnabled = renderedPauseEnabled && statusSnapshot?.canChangePause == true
        discardItem.isHidden = renderedDiscardTarget == nil
        discardItem.isEnabled = renderedDiscardTarget != nil && renderedDiscardTarget == statusSnapshot?.discardTarget
        pauseItem.toolTip = renderedPaused ? "Continue the current recording." : "Pause all recording tracks."
        automaticItem.title = options.includeScreenVideo ? "Record automatically · Audio + screen" : "Record automatically · Audio only"
        automaticItem.state = options.recordAutomatically ? .on : .off
        automaticItem.isEnabled = options.configurationEnabled
        screenVideoItem.state = options.includeScreenVideo ? .on : .off
        screenVideoItem.isEnabled = options.configurationEnabled && !captureIsOccupied
        skipItem.isHidden = renderedSkipMeeting == nil
        skipItem.isEnabled = options.configurationEnabled && renderedSkipMeeting != nil && renderedSkipMeeting == options.meetingToSkip
        retryItem.isHidden = renderedRetryMeeting == nil
        retryItem.isEnabled = options.configurationEnabled && !sessionActive && renderedRetryMeeting != nil
            && renderedRetryMeeting == options.failedMeetingToRetry
        reviewItem.title = options.pendingReviews > 0
            ? "Review meetings (\(options.pendingReviews) to file)…" : "Review meetings…"
        reviewItem.isEnabled = options.reviewAvailable
        reviewItem.subtitle = options.processingNeedsAttention ? "Processing needs attention" : nil
        let detail = [options.processingTitle, options.processingDetail].compactMap { $0 }.filter { !$0.isEmpty }
        reviewItem.toolTip = detail.isEmpty ? "Open the Processing Center." : detail.joined(separator: "\n")
        transcriptionRetryItem.title = options.transcriptionRetryInFlight
            ? "Checking unfinished transcriptions…" : "Retry unfinished transcriptions…"
        transcriptionRetryItem.isEnabled = options.transcriptionRetryEnabled && !options.transcriptionRetryInFlight
        let needsAttention = statusSnapshot?.needsAttention == true || options.processingNeedsAttention
        let busy = statusSnapshot?.phase == .starting || statusSnapshot?.phase == .stopping
        guard let button = statusItem?.button else { return }
        let title = changingPause ? " …" : paused ? (needsAttention ? " Paused !" : " Paused") : needsAttention ? (isRecording ? " REC !" : " !")
            : isRecording ? " REC" : busy ? " …" : ""
        let warning = needsAttention || paused || changingPause
        let indicator = (title, warning, isRecording, captureStatus)
        if let lastIndicator, lastIndicator == indicator { return }
        lastIndicator = indicator
        if button.title != title { button.title = title }
        button.contentTintColor = warning ? .systemOrange : isRecording ? .systemRed : nil
        button.toolTip = "Quill — \(captureStatus)"
        button.setAccessibilityValue(captureStatus)
    }

    /// Show transcription progress/failure as a second status line in the
    /// menu; nil hides it. Independent of recording state — a new recording
    /// can run while the last one transcribes.
    func updateTranscription(_ text: String?, cancelTarget: (session: String, reservation: UUID)? = nil) {
        transcriptionLabel.title = text ?? ""
        transcriptionLabel.isHidden = text == nil
        currentTranscription = cancelTarget
        // A queue rollover while the pointer is over Cancel must not retarget the click.
        if !menuIsTracking { bindTranscriptionAction() }
        cancelTranscriptionItem.isEnabled = cancelTarget != nil && displayedTranscription?.reservation == cancelTarget?.reservation
    }

    private func bindTranscriptionAction() {
        displayedTranscription = currentTranscription
        cancelTranscriptionItem.isHidden = currentTranscription == nil
        cancelTranscriptionItem.isEnabled = currentTranscription != nil
    }

    @objc private func cancelTranscriptionClicked() {
        guard let target = displayedTranscription, target.reservation == currentTranscription?.reservation else { return }
        onCancelTranscription?(target.session, target.reservation)
    }

    // Inlined Lucide feather SVG. Keeping it in source means the executable
    // has no separate resource bundle to install alongside it — true
    // single-binary.
    private static let featherSVG = """
    <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" \
    viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" \
    stroke-linecap="round" stroke-linejoin="round">\
    <path d="M12.67 19a2 2 0 0 0 1.416-.588l6.154-6.172a6 6 0 0 0-8.49-8.49L5.586 9.914A2 2 0 0 0 5 11.328V18a1 1 0 0 0 1 1z"/>\
    <path d="M16 8 2 22"/>\
    <path d="M17.5 15H9"/>\
    </svg>
    """

    private static func featherImage() -> NSImage? {
        guard let data = featherSVG.data(using: .utf8),
              let image = NSImage(data: data)
        else { return nil }
        // Menu-bar status icons are nominally 18pt tall; size the SVG to match.
        image.size = NSSize(width: 16, height: 16)
        return image
    }

    @objc private func showControlsClicked() { if showControls.isEnabled { onShowControls?() } }
    @objc private func toggleClicked() {
        guard toggleItem.isEnabled else { return }
        if renderedIsRecording {
            if let renderedStopID { onStopRecording?(renderedStopID, renderedStopRevision) }
        } else if !captureIsOccupied {
            onToggle?()
        }
    }
    @objc private func pauseClicked() {
        guard renderedPauseEnabled, let renderedStopID, let renderedStopRevision else { return }
        onPauseRecording?(renderedStopID, renderedStopRevision, renderedPaused)
    }
    @objc private func discardClicked() {
        renderedDiscardTarget?.request(current: statusSnapshot?.discardTarget, confirm: confirmDiscard,
                                       discard: onDiscardRecording)
    }
    @objc private func automaticClicked() {
        guard options.configurationEnabled else { return }
        onAutomaticRecordingChange?(!options.recordAutomatically)
    }
    @objc private func screenVideoClicked() {
        guard options.configurationEnabled, !captureIsOccupied else { return }
        onIncludeScreenVideoChange?(!options.includeScreenVideo)
    }
    @objc private func skipClicked() {
        guard options.configurationEnabled, let meeting = renderedSkipMeeting, meeting == options.meetingToSkip else { return }
        onSkipMeeting?(meeting)
    }
    @objc private func retryClicked() {
        guard options.configurationEnabled, !captureIsOccupied,
              let meeting = renderedRetryMeeting, meeting == options.failedMeetingToRetry else { return }
        onRetryMeeting?(meeting)
    }
    @objc private func settingsClicked() { onSettings?() }
    @objc private func checkForUpdatesClicked() { onCheckForUpdates?() }
    @objc private func aboutClicked() {
        NSApp.orderFrontStandardAboutPanel(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
    @objc private func reviewClicked() { if options.reviewAvailable { onReviewMeetings?() } }
    @objc private func retryTranscriptionsClicked() {
        guard options.transcriptionRetryEnabled, !options.transcriptionRetryInFlight else { return }
        onRetryTranscriptions?()
    }
    @objc private func openFolderClicked() { onOpenFolder?() }
    @objc private func quitClicked() { onQuit?() }
}

@MainActor
private final class RecordingMenuDelegate: NSObject, NSMenuDelegate {
    var onWillOpen: (() -> Void)?
    var onDidClose: (() -> Void)?
    func menuWillOpen(_ menu: NSMenu) { onWillOpen?() }
    func menuDidClose(_ menu: NSMenu) { onDidClose?() }
}
