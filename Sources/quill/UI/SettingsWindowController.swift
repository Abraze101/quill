import AppKit

enum QuillCaptureScope: String {
    case meetingWindow
    case entireScreen
}

struct QuillCaptureTarget: Equatable {
    let identifier: String
    let label: String
}

enum QuillConnection {
    case googleDrive
}

struct DriveAccountChoice: Decodable, Equatable {
    let linkID: String
    let email: String
    let profileID: String
    let name: String

    enum CodingKeys: String, CodingKey {
        case linkID = "link_id", email, profileID = "profile_id", name
    }
}

/// The app owns persistence, capture discovery, and connector setup. This window
/// only displays that state and reports explicit user actions.
struct QuillSettingsState {
    var includeScreenVideo = false
    var recordingStatus = "Ready · audio only"
    var recordingActionTitle = "Start audio recording"
    var recordingActionEnabled = true
    var recordingNeedsAttention = false
    var recordingIssue: String?
    var captureScope: QuillCaptureScope = .meetingWindow
    var captureTargets: [QuillCaptureTarget] = []
    var selectedCaptureTargetID: String?
    var captureTargetsLoading = false
    var captureTargetDetail: String?
    var localTranscription = false
    var identifySpeakers = false
    var updateWaitReason: String?
    var isRecording = false
    var isPaused = false
    var pauseEnabled = false
    var pauseActionTitle: String?
    var sessionID: String?
    var recordingRevision: Int?
    var notesStatus = "Not configured. Processing is off."
    var driveDocumentsTitle = "Save notes and transcript to Drive"
    var driveRecordingsTitle = "Upload audio and video to Drive"
    var driveDocumentsStatus = "Configure Google Drive to save notes and transcripts."
    var driveRecordingsStatus = "Configure Google Drive to upload audio and video."
    var driveAccountEmail: String?
    var driveAccountStatus = "Choose and verify a Google account before enabling Drive filing."
    var driveAccountBusy = false
    var driveRequirement = ""
    var processingTitle = "No processing status yet"
    var processingDetail = ""
    var processingNeedsAttention = false
    var processingReviewAvailable = false
    var transcriptionRetryEnabled = false
    var transcriptionRetryInFlight = false
    var notesActive = false
    var canEnableNotes = false
    var driveDocumentsActive = false
    var canEnableDriveDocuments = false
    var driveRecordingsActive = false
    var canEnableDriveRecordings = false
    var loginItem = QuillLoginItemState()
    var checkInHours = 2
    var showInDock = true
}

@MainActor
final class SettingsWindowController: NSWindowController {
    var onInstallUpdate: ((QuillUpdateChecker.Candidate) async throws -> Void)?
    var onToggleRecording: (() -> Void)?
    var onStopRecording: ((String, Int?) -> Void)?
    var onPauseRecording: ((String, Int, Bool) -> Void)?
    var onIncludeScreenVideoChange: ((Bool) -> Void)?
    var onCaptureScopeChange: ((QuillCaptureScope) -> Void)?
    var onCaptureTargetChange: ((String) -> Void)?
    var onRefreshCaptureTargets: ((_ requestPermission: Bool) -> Void)?
    var onTranscriptionChange: ((Bool) -> Void)?
    var onSpeakerIdentificationChange: ((Bool) -> Void)?
    var onSetupConnection: ((QuillConnection) -> Void)?
    var onChooseDriveAccount: (() -> Void)?
    var onSetupNotes: (() -> Void)?
    var onReviewProcessing: (() -> Void)?
    var onRestoreMenuBarIcon: (() -> Void)?
    var onRetryTranscriptions: (() -> Void)?
    var onWarningHistory: (() -> Void)?
    var onNotesChange: ((Bool) -> Void)?
    var onDriveDocumentsChange: ((Bool) -> Void)?
    var onDriveRecordingsChange: ((Bool) -> Void)?
    var onLaunchAtLoginChange: ((Bool) -> Void)?
    var onOpenLoginSettings: (() -> Void)?
    var onCheckInHoursChange: ((Int) -> Void)?
    var onShowInDockChange: ((Bool) -> Void)?

    private var state = QuillSettingsState()
    private let statusLabel = NSTextField(wrappingLabelWithString: "")
    private let issueLabel = NSTextField(wrappingLabelWithString: "")
    private let recordButton = RecordingActionButton(title: "Start audio recording")
    private let pauseButton = RecordingActionButton(title: "Pause")
    private let screenSwitch = NSButton(checkboxWithTitle: "Include screen video", target: nil, action: nil)
    private let scopePopup = NSPopUpButton(frame: .zero, pullsDown: false)
    private let targetPopup = NSPopUpButton(frame: .zero, pullsDown: false)
    private let targetLabel = NSTextField(labelWithString: "Meeting window")
    private let captureHelp = NSTextField(wrappingLabelWithString: "")
    private let captureDetail = NSTextField(wrappingLabelWithString: "")
    private var captureControls: [NSView] = []
    private let refreshButton = NSButton(title: "Refresh", target: nil, action: nil)
    private let transcriptionButton = NSButton(checkboxWithTitle: "Transcribe locally", target: nil, action: nil)
    private let speakersButton = NSButton(checkboxWithTitle: "Identify speakers locally", target: nil, action: nil)
    private let recordingDetail = NSTextField(wrappingLabelWithString: "")
    private let notesStatus = NSTextField(wrappingLabelWithString: "")
    private let processingStatus = NSTextField(wrappingLabelWithString: "")
    private let processingDetail = NSTextField(wrappingLabelWithString: "")
    private let processingButton = NSButton(title: "Review processing…", target: nil, action: nil)
    private let retryTranscriptionsButton = NSButton(title: "Retry unfinished transcriptions…", target: nil, action: nil)
    private let driveDocumentsStatus = NSTextField(wrappingLabelWithString: "")
    private let driveRecordingsStatus = NSTextField(wrappingLabelWithString: "")
    private let driveAccountStatus = NSTextField(wrappingLabelWithString: "")
    private let driveRequirement = NSTextField(wrappingLabelWithString: "")
    private let driveAccountButton = NSButton(title: "Choose account…", target: nil, action: nil)
    private var accountAlert: NSAlert?
    private var accountPopup: NSPopUpButton?
    private let notesSwitch = NSButton(checkboxWithTitle: "Create notes and suggest a company", target: nil, action: nil)
    private let driveDocumentsSwitch = NSButton(checkboxWithTitle: "Save notes and transcript to Drive", target: nil, action: nil)
    private let driveRecordingsSwitch = NSButton(checkboxWithTitle: "Upload audio and video to Drive", target: nil, action: nil)
    private let loginSwitch = NSButton(checkboxWithTitle: "Launch at login", target: nil, action: nil)
    private let loginDetail = NSTextField(wrappingLabelWithString: "")
    private let checkInPopup = NSPopUpButton(frame: .zero, pullsDown: false)
    private let dockSwitch = NSButton(checkboxWithTitle: "Show Quill in Dock", target: nil, action: nil)
    private let loginSettingsButton = NSButton(title: "Open Login Items…", target: nil, action: nil)
    private let updatesSection = NSStackView()
    private let updateButton = NSButton(title: "Check for Updates…", target: nil, action: nil)
    private let updateStatus = NSTextField(wrappingLabelWithString: "")
    private let updateActions = NSStackView()
    private let updateWaitLabel = NSTextField(wrappingLabelWithString: "")
    private let restartButton = NSButton(title: "Update and Restart", target: nil, action: nil)
    private let sourceButton = NSButton(title: "Download Source", target: nil, action: nil)
    private var installingUpdate = false
    private let lookupUpdate: @MainActor () async throws -> QuillUpdateChecker.Result
    private let openUpdateURL: @MainActor (URL) -> Bool
    private var availableUpdate: (source: URL, guide: URL, restart: QuillUpdateChecker.Candidate?)?

    init(lookupUpdate: @escaping @MainActor () async throws -> QuillUpdateChecker.Result = { try await QuillUpdateChecker.check() },
         openUpdateURL: @escaping @MainActor (URL) -> Bool = { NSWorkspace.shared.open($0) }) {
        self.lookupUpdate = lookupUpdate
        self.openUpdateURL = openUpdateURL
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 500, height: 660),
            styleMask: [.titled, .closable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Quill Settings"
        window.isReleasedWhenClosed = false
        super.init(window: window)
        buildContent()
        update(state)
        window.center()
        NotificationCenter.default.addObserver(self, selector: #selector(displayConfigurationChanged),
            name: NSApplication.didChangeScreenParametersNotification, object: nil)
    }

    required init?(coder: NSCoder) { nil }

    func show() {
        showWindow(nil)
        NSApp.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
    }

    func showUpdates() {
        show()
        checkForUpdates()
        scrollToUpdates()
    }

    func showUpdateMessage(_ message: String, reveal: Bool) {
        updateStatus.stringValue = message
        updateStatus.isHidden = false
        if reveal {
            show()
            scrollToUpdates()
        }
    }

    private func scrollToUpdates() {
        window?.contentView?.layoutSubtreeIfNeeded()
        updatesSection.scrollToVisible(updatesSection.bounds)
    }

    @objc private func checkForUpdates() {
        guard updateButton.isEnabled else { return }
        updateButton.isEnabled = false
        availableUpdate = nil
        updateActions.isHidden = true
        updateWaitLabel.isHidden = true
        updateStatus.stringValue = "Checking GitHub for a newer version…"
        updateStatus.isHidden = false
        Task {
            do {
                switch try await lookupUpdate() {
                case .current(let version):
                    updateStatus.stringValue = "Quill \(version) is up to date."
                case .localNewer(let installed, let published):
                    updateStatus.stringValue = "This Mac has Quill \(installed). GitHub has \(published). Your version is newer."
                case .available(let installed, let published, let source, let guide, let restart):
                    availableUpdate = (source, guide, restart)
                    let fallback = restart == nil ? " Follow the guide to install the source update." : ""
                    updateStatus.stringValue = "Quill \(published) is available. This Mac has \(installed).\(fallback)"
                    restartButton.isHidden = restart == nil
                    sourceButton.isHidden = restart != nil
                    updateRestartAvailability()
                }
            } catch {
                updateStatus.stringValue = "Couldn’t check for updates. \(error.localizedDescription)"
            }
            let wasVisible = window?.isVisible == true && !updatesSection.visibleRect.isEmpty
            updateActions.isHidden = availableUpdate == nil
            updateButton.isEnabled = true
            if wasVisible { scrollToUpdates() }
        }
    }

    private func updateRestartAvailability() {
        let reason = state.updateWaitReason ?? (state.isRecording ? "Finish the recording before updating Quill." : nil)
        restartButton.isEnabled = !installingUpdate && reason == nil
        updateWaitLabel.stringValue = reason ?? ""
        updateWaitLabel.isHidden = availableUpdate?.restart == nil || installingUpdate || reason == nil
    }

    @objc private func installAndRestart() {
        guard restartButton.isEnabled, !installingUpdate, state.updateWaitReason == nil, !state.isRecording,
              let candidate = availableUpdate?.restart, let onInstallUpdate else { return }
        installingUpdate = true
        updateButton.isEnabled = false
        updateRestartAvailability()
        updateStatus.stringValue = "Preparing Quill \(candidate.version)…"
        Task {
            do {
                try await onInstallUpdate(candidate)
                updateStatus.stringValue = "Restarting Quill…"
            } catch {
                installingUpdate = false
                updateButton.isEnabled = true
                updateRestartAvailability()
                sourceButton.isHidden = false
                updateStatus.stringValue = "Couldn’t install the update. \(error.localizedDescription)"
            }
        }
    }

    @objc private func openUpdateGuide() { openUpdateLink(availableUpdate?.guide) }
    @objc private func downloadUpdateSource() { openUpdateLink(availableUpdate?.source) }

    private func openUpdateLink(_ url: URL?) {
        if let url, !openUpdateURL(url) {
            updateStatus.stringValue = "Your browser couldn’t open the link. Try again."
        }
    }

    func update(_ state: QuillSettingsState) {
        self.state = state
        updateRestartAvailability()
        statusLabel.stringValue = state.recordingStatus
        statusLabel.textColor = state.recordingNeedsAttention ? .systemRed : state.isPaused ? .systemOrange : .labelColor
        issueLabel.stringValue = state.recordingIssue ?? ""
        issueLabel.isHidden = state.recordingIssue?.isEmpty != false
        recordButton.title = state.recordingActionTitle
        recordButton.isEnabled = state.recordingActionEnabled
        let renderedSessionID = state.sessionID
        let renderedRevision = state.recordingRevision
        let renderedRecording = state.isRecording || state.isPaused
        recordButton.onClick = { [weak self] in
            guard let self else { return }
            if renderedRecording, let renderedSessionID { self.onStopRecording?(renderedSessionID, renderedRevision) }
            else if !renderedRecording, !self.state.isRecording, !self.state.isPaused { self.onToggleRecording?() }
        }
        let renderedPaused = state.isPaused
        let canChangePause = state.pauseEnabled && renderedRecording && renderedSessionID != nil && renderedRevision != nil
        pauseButton.title = state.pauseActionTitle ?? (renderedPaused ? "Resume" : "Pause")
        pauseButton.isHidden = !renderedRecording
        pauseButton.isEnabled = canChangePause
        pauseButton.image = NSImage(systemSymbolName: renderedPaused ? "play.fill" : "pause.fill", accessibilityDescription: nil)
        pauseButton.imagePosition = .imageLeading
        pauseButton.setAccessibilityLabel(renderedPaused ? "Resume recording" : "Pause recording")
        pauseButton.toolTip = renderedPaused ? "Continue the current recording." : "Pause all recording tracks."
        pauseButton.onClick = { [weak self] in
            if canChangePause, let renderedSessionID, let renderedRevision {
                self?.onPauseRecording?(renderedSessionID, renderedRevision, renderedPaused)
            }
        }
        screenSwitch.state = state.includeScreenVideo ? .on : .off
        screenSwitch.isEnabled = !renderedRecording
        scopePopup.selectItem(at: state.captureScope == .meetingWindow ? 0 : 1)
        let canSelectScreen = state.includeScreenVideo && !renderedRecording && !state.captureTargetsLoading
        scopePopup.isEnabled = canSelectScreen
        targetLabel.stringValue = state.captureScope == .meetingWindow ? "Meeting window" : "Display"
        updateCaptureTargets()
        targetPopup.isEnabled = canSelectScreen && !state.captureTargets.isEmpty
        refreshButton.isEnabled = canSelectScreen
        refreshButton.title = state.captureTargetsLoading ? "Refreshing…" : "Refresh"
        for control in captureControls { control.isHidden = !state.includeScreenVideo }
        captureHelp.stringValue = state.captureScope == .meetingWindow
            ? "Only this window is captured. Switching tabs may expose other content."
            : "Everything visible on this display is recorded."
        captureDetail.stringValue = state.captureTargetDetail ?? ""
        captureDetail.isHidden = !state.includeScreenVideo || state.captureTargetDetail?.isEmpty != false
        transcriptionButton.state = state.localTranscription ? .on : .off
        transcriptionButton.isEnabled = !state.isRecording
        speakersButton.state = state.identifySpeakers ? .on : .off
        speakersButton.isEnabled = state.localTranscription && !state.isRecording
        recordingDetail.stringValue = "Stop recording to change capture or transcription settings."
        recordingDetail.isHidden = !renderedRecording
        notesStatus.stringValue = state.notesStatus
        notesStatus.isHidden = state.notesStatus.isEmpty
        processingStatus.stringValue = state.processingTitle
        processingStatus.textColor = state.processingNeedsAttention ? .systemOrange : .labelColor
        processingDetail.stringValue = state.processingDetail
        processingDetail.isHidden = state.processingDetail.isEmpty
        processingButton.isEnabled = state.processingReviewAvailable
        retryTranscriptionsButton.isEnabled = state.transcriptionRetryEnabled && !state.transcriptionRetryInFlight
        retryTranscriptionsButton.title = state.transcriptionRetryInFlight ? "Checking recordings…" : "Retry unfinished transcriptions…"
        driveDocumentsStatus.stringValue = state.driveDocumentsStatus
        driveDocumentsStatus.isHidden = state.driveDocumentsStatus.isEmpty || state.driveDocumentsStatus == state.driveAccountStatus
        driveRecordingsStatus.stringValue = state.driveRecordingsStatus
        driveRecordingsStatus.isHidden = state.driveRecordingsStatus.isEmpty || state.driveRecordingsStatus == state.driveAccountStatus
        driveAccountStatus.stringValue = state.driveAccountStatus
        driveRequirement.stringValue = state.driveRequirement
        driveRequirement.isHidden = state.driveRequirement.isEmpty
        driveAccountButton.title = state.driveAccountBusy ? "Checking…" : state.driveAccountEmail == nil ? "Choose account…" : "Change / verify…"
        driveAccountButton.isEnabled = !state.driveAccountBusy
        driveDocumentsSwitch.title = state.driveDocumentsTitle
        driveRecordingsSwitch.title = state.driveRecordingsTitle
        notesSwitch.state = state.notesActive ? .on : .off
        notesSwitch.isEnabled = state.notesActive || state.canEnableNotes
        driveDocumentsSwitch.state = state.driveDocumentsActive ? .on : .off
        driveDocumentsSwitch.isEnabled = state.driveDocumentsActive || state.canEnableDriveDocuments
        driveRecordingsSwitch.state = state.driveRecordingsActive ? .on : .off
        driveRecordingsSwitch.isEnabled = state.driveRecordingsActive || state.canEnableDriveRecordings
        loginSwitch.state = state.loginItem.requiresApproval ? .mixed : state.loginItem.enabled ? .on : .off
        loginSwitch.isEnabled = state.loginItem.canChange
        loginDetail.stringValue = state.loginItem.detail
        loginDetail.isHidden = state.loginItem.detail.isEmpty
        loginSettingsButton.isHidden = !state.loginItem.requiresApproval
        checkInPopup.selectItem(withTag: state.checkInHours)
        checkInPopup.isEnabled = !renderedRecording
        dockSwitch.state = state.showInDock ? .on : .off
    }

    private func updateCaptureTargets() {
        let byID = Dictionary(grouping: state.captureTargets, by: \.identifier)
        let selectedMatches = state.selectedCaptureTargetID.flatMap { byID[$0] } ?? []
        let placeholder: String
        if state.captureTargetsLoading {
            placeholder = "Loading available targets…"
        } else if selectedMatches.count > 1 {
            placeholder = "Displays share the same identifier"
        } else if state.selectedCaptureTargetID != nil && selectedMatches.isEmpty {
            placeholder = state.captureScope == .entireScreen ? "Selected display is unavailable" : "Selected window is unavailable"
        } else {
            placeholder = state.captureScope == .meetingWindow ? "Select a Chrome window…" : "Select a display…"
        }
        let displayedTargets = targetPopup.itemArray.dropFirst().map {
            QuillCaptureTarget(identifier: $0.representedObject as? String ?? "", label: $0.title)
        }
        // Elapsed-time updates must not tear down a popup the user is browsing.
        if targetPopup.itemArray.first?.title != placeholder || displayedTargets != state.captureTargets {
            targetPopup.removeAllItems()
            targetPopup.addItem(withTitle: placeholder)
            targetPopup.lastItem?.isEnabled = false
            for target in state.captureTargets {
                let item = NSMenuItem(title: target.label, action: nil, keyEquivalent: "")
                item.representedObject = target.identifier
                item.isEnabled = byID[target.identifier]?.count == 1
                item.toolTip = item.isEnabled ? target.label : "macOS reports the same identifier for multiple displays."
                targetPopup.menu?.addItem(item)
            }
        }
        if selectedMatches.count == 1,
           let item = targetPopup.itemArray.first(where: { $0.representedObject as? String == selectedMatches[0].identifier }) {
            if targetPopup.selectedItem !== item { targetPopup.select(item) }
        } else if targetPopup.indexOfSelectedItem != 0 {
            targetPopup.selectItem(at: 0)
        }
        targetPopup.toolTip = targetPopup.selectedItem?.title
    }

    private func buildContent() {
        guard let content = window?.contentView else { return }
        // Connection messages and capture errors can wrap beyond the normal
        // window height. Keep every control reachable without resizing content.
        let scroll = NSScrollView()
        scroll.translatesAutoresizingMaskIntoConstraints = false
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.drawsBackground = false
        content.addSubview(scroll)
        NSLayoutConstraint.activate([
            scroll.leadingAnchor.constraint(equalTo: content.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: content.trailingAnchor),
            scroll.topAnchor.constraint(equalTo: content.topAnchor),
            scroll.bottomAnchor.constraint(equalTo: content.bottomAnchor)
        ])
        let document = SettingsDocumentView()
        document.translatesAutoresizingMaskIntoConstraints = false
        scroll.documentView = document
        document.widthAnchor.constraint(equalTo: scroll.contentView.widthAnchor).isActive = true

        let root = NSStackView()
        root.orientation = .vertical
        root.alignment = .leading
        root.spacing = 12
        root.translatesAutoresizingMaskIntoConstraints = false
        document.addSubview(root)
        NSLayoutConstraint.activate([
            root.leadingAnchor.constraint(equalTo: document.leadingAnchor, constant: 24),
            root.trailingAnchor.constraint(equalTo: document.trailingAnchor, constant: -24),
            root.topAnchor.constraint(equalTo: document.topAnchor, constant: 22),
            root.bottomAnchor.constraint(equalTo: document.bottomAnchor, constant: -24)
        ])

        add(heading("Recording"), to: root)
        statusLabel.font = .systemFont(ofSize: NSFont.systemFontSize, weight: .semibold)
        statusLabel.setAccessibilityLabel("Recording status")
        statusLabel.setContentCompressionResistancePriority(.required, for: .vertical)
        add(statusLabel, to: root)
        add(detail(issueLabel), to: root)
        issueLabel.textColor = .systemRed
        screenSwitch.target = self
        screenSwitch.action = #selector(screenVideoChanged)
        add(screenSwitch, to: root)
        recordButton.bezelStyle = .rounded
        recordButton.setAccessibilityIdentifier("quill-recording-toggle")
        pauseButton.setAccessibilityIdentifier("quill-recording-pause")
        let recordingActions = NSStackView(views: [pauseButton, recordButton])
        recordingActions.orientation = .horizontal
        recordingActions.alignment = .centerY
        recordingActions.distribution = .fillEqually
        recordingActions.spacing = 8
        add(recordingActions, to: root)

        let apps = NSTextField(labelWithString: "Meet & Zoom in Chrome")
        apps.textColor = .secondaryLabelColor
        add(row(label: "Automatic detection", control: apps), to: root)

        scopePopup.addItems(withTitles: ["Meeting window", "One display"])
        scopePopup.target = self
        scopePopup.action = #selector(scopeChanged)
        scopePopup.setAccessibilityLabel("Screen capture scope")
        let scopeRow = row(label: "Capture", control: scopePopup)
        add(scopeRow, to: root)

        targetPopup.target = self
        targetPopup.action = #selector(targetChanged)
        targetPopup.menu?.autoenablesItems = false
        targetPopup.setAccessibilityLabel("Screen capture target")
        targetPopup.cell?.lineBreakMode = .byTruncatingMiddle
        targetPopup.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        refreshButton.target = self
        refreshButton.action = #selector(refreshClicked)
        let targetControls = NSStackView(views: [targetPopup, refreshButton])
        targetControls.orientation = .horizontal
        targetControls.spacing = 8
        targetControls.alignment = .centerY
        add(targetLabel, to: root)
        add(targetControls, to: root)
        targetPopup.widthAnchor.constraint(greaterThanOrEqualToConstant: 260).isActive = true
        add(detail(captureHelp), to: root)
        add(detail(captureDetail), to: root)
        captureControls = [scopeRow, targetLabel, targetControls, captureHelp]

        transcriptionButton.target = self
        transcriptionButton.action = #selector(transcriptionChanged)
        transcriptionButton.toolTip = "Transcribes on this Mac after recording stops."
        add(transcriptionButton, to: root)
        add(detail(recordingDetail), to: root)
        speakersButton.target = self
        speakersButton.action = #selector(speakersChanged)
        speakersButton.toolTip = "Uses spoken introductions and supported meeting activity to name speakers. Uncertain voices keep speaker numbers."
        add(speakersButton, to: root)

        add(separator(), to: root)
        add(heading("Recording safeguards"), to: root)
        for hours in [1, 2, 4] {
            checkInPopup.addItem(withTitle: "\(hours) \(hours == 1 ? "hour" : "hours")")
            checkInPopup.lastItem?.tag = hours
        }
        checkInPopup.target = self
        checkInPopup.action = #selector(checkInChanged)
        checkInPopup.setAccessibilityLabel("Recording check-in after")
        checkInPopup.toolTip = "Applies to all recordings. Choosing Continue adds one hour."
        add(row(label: "Remind me after", control: checkInPopup), to: root)
        add(detail(NSTextField(wrappingLabelWithString: "Stops and saves locally after 5 minutes without a reply.")), to: root)
        dockSwitch.target = self
        dockSwitch.action = #selector(dockChanged)
        add(dockSwitch, to: root)
        add(separator(), to: root)
        add(heading("After the meeting"), to: root)
        processingButton.target = self
        processingButton.action = #selector(processingClicked)
        processingButton.setAccessibilityIdentifier("quill-review-processing")
        add(row(label: "Processing", control: processingButton), to: root)
        add(detail(processingStatus), to: root)
        add(detail(processingDetail), to: root)
        retryTranscriptionsButton.target = self
        retryTranscriptionsButton.action = #selector(retryTranscriptionsClicked)
        retryTranscriptionsButton.setAccessibilityIdentifier("quill-retry-transcriptions")
        add(row(label: "Transcription", control: retryTranscriptionsButton), to: root)
        let notesButton = NSButton(title: "Configuration…", target: self, action: #selector(notesSetupClicked))
        notesButton.setAccessibilityLabel("Open meeting notes configuration")
        add(row(label: "Meeting notes & action items", control: notesButton), to: root)
        notesSwitch.target = self
        notesSwitch.action = #selector(notesChanged)
        notesSwitch.toolTip = "Requires local transcription. Turning off notes also turns off Drive filing."
        add(notesSwitch, to: root)
        add(detail(notesStatus), to: root)

        add(separator(), to: root)
        add(heading("Connections"), to: root)
        let driveButton = NSButton(title: "Configuration…", target: self, action: #selector(driveSetupClicked))
        driveButton.setAccessibilityLabel("Open Google Drive configuration")
        add(row(label: "Google Drive", control: driveButton), to: root)
        driveAccountButton.target = self
        driveAccountButton.action = #selector(chooseDriveAccountClicked)
        driveAccountButton.setAccessibilityIdentifier("quill-drive-account-choose")
        driveAccountStatus.setAccessibilityIdentifier("quill-drive-account-status")
        add(row(label: "Google account", control: driveAccountButton), to: root)
        add(detail(driveAccountStatus), to: root)
        add(detail(driveRequirement), to: root)
        driveDocumentsSwitch.target = self
        driveDocumentsSwitch.action = #selector(driveDocumentsChanged)
        driveDocumentsSwitch.setAccessibilityIdentifier("quill-drive-documents")
        driveDocumentsSwitch.toolTip = "New completed meetings only. Existing holds stay on hold; uploads already running may finish."
        add(driveDocumentsSwitch, to: root)
        add(detail(driveDocumentsStatus), to: root)
        driveRecordingsSwitch.target = self
        driveRecordingsSwitch.action = #selector(driveRecordingsChanged)
        driveRecordingsSwitch.setAccessibilityIdentifier("quill-drive-recordings")
        driveRecordingsSwitch.toolTip = driveDocumentsSwitch.toolTip
        add(driveRecordingsSwitch, to: root)
        add(detail(driveRecordingsStatus), to: root)
        add(detail(NSTextField(wrappingLabelWithString: "Drive files inherit the selected folder’s access.")), to: root)
        add(separator(), to: root)
        add(heading("Startup"), to: root)
        loginSwitch.allowsMixedState = true
        loginSwitch.target = self
        loginSwitch.action = #selector(loginChanged)
        loginSwitch.setAccessibilityIdentifier("quill-launch-at-login")
        add(loginSwitch, to: root)
        add(detail(loginDetail), to: root)
        loginSettingsButton.target = self
        loginSettingsButton.action = #selector(loginSettingsClicked)
        add(loginSettingsButton, to: root)
        add(separator(), to: root)
        let warnings = NSButton(title: "Recent warnings…", target: self, action: #selector(warningsClicked))
        warnings.setAccessibilityIdentifier("quill-recent-warnings")
        let restoreMenu = NSButton(title: "Restore menu bar icon", target: self, action: #selector(restoreMenuIcon))
        restoreMenu.setAccessibilityIdentifier("quill-restore-menu-icon")
        restoreMenu.toolTip = "Reconnect the feather menu without restarting Quill."
        add(row(label: "Diagnostics", control: NSStackView(views: [warnings, restoreMenu])), to: root)
        updatesSection.orientation = .vertical
        updatesSection.alignment = .leading
        updatesSection.spacing = 6
        updateButton.target = self
        updateButton.action = #selector(checkForUpdates)
        updateButton.setAccessibilityIdentifier("quill-check-for-updates")
        let about = NSButton(title: "About Quill…", target: NSApp, action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)))
        about.setAccessibilityIdentifier("quill-about")
        let softwareButtons = NSStackView(views: [about, updateButton])
        add(row(label: "Software updates", control: softwareButtons), to: updatesSection)
        updateStatus.setAccessibilityIdentifier("quill-update-status")
        add(detail(updateStatus), to: updatesSection)
        updateStatus.isHidden = true
        add(detail(updateWaitLabel), to: updatesSection)
        updateWaitLabel.isHidden = true
        restartButton.target = self
        restartButton.action = #selector(installAndRestart)
        restartButton.setAccessibilityIdentifier("quill-update-restart")
        updateActions.addArrangedSubview(restartButton)
        updateActions.addArrangedSubview(NSButton(title: "Installation Guide", target: self, action: #selector(openUpdateGuide)))
        sourceButton.target = self
        sourceButton.action = #selector(downloadUpdateSource)
        updateActions.addArrangedSubview(sourceButton)
        updatesSection.addArrangedSubview(updateActions)
        updateActions.isHidden = true
        add(updatesSection, to: root)
    }

    private func add(_ view: NSView, to stack: NSStackView) {
        stack.addArrangedSubview(view)
        view.translatesAutoresizingMaskIntoConstraints = false
        view.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
    }

    private func row(label: String, control: NSView) -> NSStackView {
        let label = NSTextField(labelWithString: label)
        let space = NSView()
        space.setContentHuggingPriority(.defaultLow, for: .horizontal)
        let row = NSStackView(views: [label, space, control])
        row.orientation = .horizontal
        row.alignment = .centerY
        row.spacing = 12
        control.setContentHuggingPriority(.required, for: .horizontal)
        return row
    }

    private func heading(_ text: String) -> NSTextField {
        let label = NSTextField(labelWithString: text)
        label.font = .systemFont(ofSize: NSFont.systemFontSize, weight: .semibold)
        return label
    }

    private func detail(_ label: NSTextField) -> NSTextField {
        label.font = .systemFont(ofSize: NSFont.smallSystemFontSize)
        label.textColor = .secondaryLabelColor
        label.preferredMaxLayoutWidth = 452
        label.setContentCompressionResistancePriority(.required, for: .vertical)
        return label
    }

    private func separator() -> NSBox {
        let box = NSBox()
        box.boxType = .separator
        return box
    }

    @objc private func scopeChanged() {
        guard state.includeScreenVideo, !state.isRecording, !state.isPaused, !state.captureTargetsLoading else { return }
        let scope: QuillCaptureScope = scopePopup.indexOfSelectedItem == 0 ? .meetingWindow : .entireScreen
        onCaptureScopeChange?(scope)
        update(state)
    }

    @objc private func targetChanged() {
        guard state.includeScreenVideo, !state.isRecording, !state.isPaused, !state.captureTargetsLoading,
              let item = targetPopup.selectedItem, item.isEnabled, let target = item.representedObject as? String else { return }
        onCaptureTargetChange?(target)
        update(state)
    }

    @objc private func refreshClicked() {
        guard state.includeScreenVideo, !state.isRecording, !state.isPaused, !state.captureTargetsLoading else { return }
        onRefreshCaptureTargets?(true)
    }

    @objc private func displayConfigurationChanged() {
        guard window?.isVisible == true, state.includeScreenVideo, !state.isRecording, !state.isPaused else { return }
        onRefreshCaptureTargets?(false)
    }

    @objc private func screenVideoChanged() {
        guard !state.isRecording, !state.isPaused else { return }
        onIncludeScreenVideoChange?(screenSwitch.state == .on)
        update(state)
    }

    @objc private func transcriptionChanged() {
        guard !state.isRecording else { return }
        onTranscriptionChange?(transcriptionButton.state == .on)
        update(state)
    }

    @objc private func speakersChanged() {
        guard state.localTranscription, !state.isRecording else { return }
        onSpeakerIdentificationChange?(speakersButton.state == .on)
        update(state)
    }

    @objc private func notesSetupClicked() { onSetupNotes?() }
    @objc private func processingClicked() { onReviewProcessing?() }
    @objc private func restoreMenuIcon() { onRestoreMenuBarIcon?() }
    @objc private func retryTranscriptionsClicked() {
        guard state.transcriptionRetryEnabled, !state.transcriptionRetryInFlight else { return }
        onRetryTranscriptions?()
    }
    @objc private func warningsClicked() { onWarningHistory?() }
    @objc private func driveSetupClicked() { onSetupConnection?(.googleDrive) }
    @objc private func chooseDriveAccountClicked() { onChooseDriveAccount?() }

    func chooseDriveAccount(_ accounts: [DriveAccountChoice], currentEmail: String?, completion: @escaping (DriveAccountChoice?) -> Void) {
        guard let window, accountAlert == nil else { return }
        let alert = NSAlert()
        alert.messageText = "Choose your Google Drive account"
        alert.informativeText = "Choose the account that owns your meeting folders."
        alert.addButton(withTitle: "Use this account")
        alert.addButton(withTitle: "Cancel")
        alert.buttons[0].isEnabled = false
        let popup = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 390, height: 30), pullsDown: false)
        popup.addItem(withTitle: "Choose an account…")
        for account in accounts {
            popup.addItem(withTitle: account.email + (account.email == currentEmail ? " (current)" : ""))
        }
        popup.target = self
        popup.action = #selector(driveAccountSelectionChanged)
        popup.setAccessibilityLabel("Google account for meeting files")
        popup.setAccessibilityIdentifier("quill-drive-account-picker")
        alert.accessoryView = popup
        accountAlert = alert
        accountPopup = popup
        alert.beginSheetModal(for: window) { [weak self] response in
            let index = popup.indexOfSelectedItem - 1
            self?.accountAlert = nil
            self?.accountPopup = nil
            completion(response == .alertFirstButtonReturn && accounts.indices.contains(index) ? accounts[index] : nil)
        }
    }

    @objc private func driveAccountSelectionChanged() {
        accountAlert?.buttons.first?.isEnabled = (accountPopup?.indexOfSelectedItem ?? 0) > 0
    }
    @objc private func notesChanged() {
        guard state.notesActive || state.canEnableNotes else { return }
        onNotesChange?(notesSwitch.state == .on)
        update(state)
    }
    @objc private func driveDocumentsChanged() {
        guard state.driveDocumentsActive || state.canEnableDriveDocuments else { return }
        onDriveDocumentsChange?(driveDocumentsSwitch.state == .on)
        update(state)
    }
    @objc private func driveRecordingsChanged() {
        guard state.driveRecordingsActive || state.canEnableDriveRecordings else { return }
        onDriveRecordingsChange?(driveRecordingsSwitch.state == .on)
        update(state)
    }
    @objc private func loginChanged() {
        guard state.loginItem.canChange else { return }
        onLaunchAtLoginChange?(!state.loginItem.enabled && !state.loginItem.requiresApproval)
        update(state)
    }
    @objc private func checkInChanged() {
        guard !state.isRecording, !state.isPaused, let hours = checkInPopup.selectedItem?.tag, [1, 2, 4].contains(hours) else { return }
        onCheckInHoursChange?(hours)
        update(state)
    }
    @objc private func dockChanged() {
        onShowInDockChange?(dockSwitch.state == .on)
        update(state)
    }
    @objc private func loginSettingsClicked() { onOpenLoginSettings?() }
}

private final class SettingsDocumentView: NSView {
    override var isFlipped: Bool { true }
}
