import SwiftUI

/// Full settings sheet
struct SettingsView: View {
    @EnvironmentObject var viewModel: TrackerViewModel
    @Environment(\.dismiss) var dismiss

    @State private var showPassword = true
    @State private var validationError: String? = nil
    @State private var isCheckingPassword = false
    @State private var showDisconnect = false

    // Local state to avoid updating settings while typing.
    // eventId is staged here too (not bound live) so changing the event does
    // not repoint the running idle/tracking session before the new password
    // is confirmed on Done — otherwise the session auths the new event with
    // the old password and self-rate-limits, blocking the save.
    @State private var tempSailorId: String = ""
    @State private var tempPassword: String = ""
    @State private var tempServerHost: String = ""
    @State private var tempServerPort: Int = 41234
    @State private var tempEventId: Int = 0

    // Track original auth values to detect changes
    @State private var originalSailorId: String = ""
    @State private var originalPassword: String = ""
    @State private var originalEventId: Int = 0

    #if SIDELOAD
    @State private var isCheckingUpdate = false
    @State private var updateMessage: String? = nil
    @State private var updateURL: String? = nil
    @State private var showUpdateAlert = false
    #endif

    var body: some View {
        NavigationView {
            Form {
                // Identity Section - Your Name first (everyone needs this)
                Section("Identity") {
                    HStack {
                        Text("Your Name")
                        Spacer()
                        TextField("e.g., S07", text: $tempSailorId)
                            .textFieldStyle(.roundedBorder)
                            .frame(width: 120)
                            .multilineTextAlignment(.trailing)
                            .autocorrectionDisabled()
                            .textInputAutocapitalization(.never)
                    }
                }

                // Authentication Section - Password needed by most users
                Section("Authentication") {
                    HStack {
                        Text("Password")
                        Spacer()
                        if showPassword {
                            TextField("", text: $tempPassword)
                                .textFieldStyle(.roundedBorder)
                                .frame(width: 150)
                                .multilineTextAlignment(.trailing)
                                .autocorrectionDisabled()
                                .textInputAutocapitalization(.never)
                        } else {
                            SecureField("", text: $tempPassword)
                                .textFieldStyle(.roundedBorder)
                                .frame(width: 150)
                                .multilineTextAlignment(.trailing)
                        }
                    }

                    Toggle("Show Password", isOn: $showPassword)
                }

                // Event Section
                Section("Event") {
                    if viewModel.isLoadingEvents {
                        HStack {
                            Text("Loading events...")
                            Spacer()
                            ProgressView()
                        }
                    } else if viewModel.events.isEmpty {
                        HStack {
                            Text("Event ID")
                            Spacer()
                            TextField("1", value: $tempEventId, format: .number)
                                .textFieldStyle(.roundedBorder)
                                .frame(width: 80)
                                .multilineTextAlignment(.trailing)
                                .keyboardType(.numberPad)
                        }

                        Button("Refresh Events") {
                            Task {
                                await viewModel.fetchEvents()
                            }
                        }
                    } else {
                        Picker("Event", selection: $tempEventId) {
                            ForEach(viewModel.events) { event in
                                Text(event.name).tag(event.eid)
                            }
                        }
                        .onChange(of: tempEventId) { newEventId in
                            // Auto-fill saved password for this event if available
                            if let savedPassword = PreferencesManager.shared.getEventPassword(eventId: newEventId) {
                                tempPassword = savedPassword
                            }
                        }
                    }
                }

                // Advanced Section
                Section("Advanced") {
                    Toggle("Tracking Buzz", isOn: $viewModel.trackerBeep)

                    Text("Vibrates each minute to remind you the tracker is running")
                        .font(.caption)
                        .foregroundColor(.gray)

                    // Volume-combo assist trigger — compiled out of App Store builds.
                    #if !APPSTORE
                    Toggle("Volume Button Assist", isOn: $viewModel.volumeAssist)

                    Text("Press volume up+down together to toggle assist")
                        .font(.caption)
                        .foregroundColor(.gray)
                    #endif
                }

                // Role Section - less commonly changed
                Section("Role") {
                    Picker("Role", selection: $viewModel.role) {
                        ForEach(TrackerRole.allCases, id: \.self) { role in
                            Text(role.displayName).tag(role)
                        }
                    }
                }

                // Server Section - rarely changed, at bottom
                Section("Server") {
                    HStack {
                        Text("Host")
                        Spacer()
                        TextField("wstracker.org", text: $tempServerHost)
                            .textFieldStyle(.roundedBorder)
                            .frame(width: 180)
                            .multilineTextAlignment(.trailing)
                            .autocorrectionDisabled()
                            .textInputAutocapitalization(.never)
                            .keyboardType(.URL)
                    }

                    HStack {
                        Text("Port")
                        Spacer()
                        TextField("41234", value: $tempServerPort, format: .number.grouping(.never))
                            .textFieldStyle(.roundedBorder)
                            .frame(width: 100)
                            .multilineTextAlignment(.trailing)
                            .keyboardType(.numberPad)
                    }
                }

                // Disconnect: stop tracking and idle; the server no longer sees this phone
                if viewModel.isTracking || viewModel.isIdleMode {
                    Section {
                        Button(role: .destructive) {
                            showDisconnect = true
                        } label: {
                            Text("Disconnect")
                        }
                    } footer: {
                        Text("Stops the tracker, including idle mode, until you press Reconnect or Start Tracking.")
                    }
                }

                // Version Section
                Section {
                    HStack {
                        Text("Version")
                        Spacer()
                        Text(appVersion)
                            .foregroundColor(.gray)
                    }
                }

                #if SIDELOAD
                Section {
                    Button(action: {
                        isCheckingUpdate = true
                        Task {
                            let result = await UpdateChecker.checkForUpdate()
                            await MainActor.run {
                                isCheckingUpdate = false
                                switch result {
                                case .updateAvailable(let info):
                                    var msg = "Version \(info.version) (build \(info.buildNumber)) is available."
                                    if !info.changelog.isEmpty {
                                        msg += "\n\n\(info.changelog)"
                                    }
                                    updateMessage = msg
                                    updateURL = info.url
                                    showUpdateAlert = true
                                case .noUpdate:
                                    updateMessage = "You have the latest version."
                                    updateURL = nil
                                    showUpdateAlert = true
                                case .error(let msg):
                                    updateMessage = msg
                                    updateURL = nil
                                    showUpdateAlert = true
                                }
                            }
                        }
                    }) {
                        HStack {
                            Text("Check for Updates")
                            Spacer()
                            if isCheckingUpdate {
                                ProgressView()
                            }
                        }
                    }
                    .disabled(isCheckingUpdate)
                }
                #endif
            }
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .overlay {
                if showDisconnect {
                    SlideToConfirmOverlay(
                        title: "Disconnect",
                        message: viewModel.isTracking
                            ? "Stop tracking and disconnect? Race officials won't see this phone until you press Reconnect or Start Tracking."
                            : "Race officials won't see this phone until you press Reconnect or Start Tracking.",
                        fillColor: .red,
                        onConfirm: {
                            showDisconnect = false
                            viewModel.disconnect()
                            dismiss()
                        },
                        onDismiss: { showDisconnect = false }
                    )
                }
            }
            .toolbar {
                ToolbarItem(placement: .navigationBarTrailing) {
                    Button(isCheckingPassword ? "..." : "Done") {
                        // Validate required fields
                        if tempSailorId.isEmpty && tempPassword.isEmpty {
                            validationError = "Name and password are required"
                            return
                        }
                        if tempSailorId.isEmpty {
                            validationError = "Your name is required"
                            return
                        }
                        if tempPassword.isEmpty {
                            validationError = "Password is required"
                            return
                        }

                        // Check if auth fields changed
                        let authFieldsChanged = tempSailorId != originalSailorId ||
                            tempPassword != originalPassword ||
                            tempEventId != originalEventId

                        if authFieldsChanged {
                            // Check password with server
                            isCheckingPassword = true
                            Task { @MainActor in
                                let networkManager = NetworkManager()
                                await networkManager.configure(
                                    host: tempServerHost,
                                    port: UInt16(tempServerPort)
                                )
                                let osVersion = "iOS \(UIDevice.current.systemVersion)"
                                let result = await networkManager.checkPassword(
                                    eventId: tempEventId,
                                    password: tempPassword,
                                    userId: tempSailorId,
                                    userOs: osVersion,
                                    userVer: appVersion
                                )

                                isCheckingPassword = false

                                switch result {
                                case .success:
                                    viewModel.sailorId = tempSailorId
                                    viewModel.password = tempPassword
                                    viewModel.serverHost = tempServerHost
                                    viewModel.serverPort = tempServerPort
                                    // Commit the staged event only after a successful auth check
                                    viewModel.eventId = tempEventId
                                    // Save password for this event for quick switching
                                    PreferencesManager.shared.saveEventPassword(eventId: tempEventId, password: tempPassword)
                                    dismiss()
                                case .failure(let error):
                                    validationError = error.localizedDescription
                                }
                            }
                        } else {
                            // No auth fields changed, save directly
                            viewModel.sailorId = tempSailorId
                            viewModel.password = tempPassword
                            viewModel.serverHost = tempServerHost
                            viewModel.serverPort = tempServerPort
                            viewModel.eventId = tempEventId
                            // Save password for this event for quick switching
                            PreferencesManager.shared.saveEventPassword(eventId: tempEventId, password: tempPassword)
                            dismiss()
                        }
                    }
                    .disabled(isCheckingPassword)
                }
            }
            .alert("Required Fields", isPresented: .init(
                get: { validationError != nil },
                set: { if !$0 { validationError = nil } }
            )) {
                Button("OK", role: .cancel) { }
            } message: {
                Text(validationError ?? "")
            }
            #if SIDELOAD
            .alert(updateURL != nil ? "Update Available" : "Updates", isPresented: $showUpdateAlert) {
                if let urlStr = updateURL, let url = URL(string: urlStr) {
                    Button("Update") {
                        UIApplication.shared.open(url)
                    }
                    Button("Later", role: .cancel) { }
                } else {
                    Button("OK", role: .cancel) { }
                }
            } message: {
                Text(updateMessage ?? "")
            }
            #endif
            .onAppear {
                // Load current values into temp state
                tempSailorId = viewModel.sailorId
                tempPassword = viewModel.password
                tempServerHost = viewModel.serverHost
                tempServerPort = viewModel.serverPort
                tempEventId = viewModel.eventId
                // Track original auth values
                originalSailorId = viewModel.sailorId
                originalPassword = viewModel.password
                originalEventId = viewModel.eventId
                Task {
                    await viewModel.fetchEvents()
                }
            }
        }
    }

    private var appVersion: String {
        let version = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "1.0"
        let build = Bundle.main.infoDictionary?["CFBundleVersion"] as? String ?? "1"
        let gitHash = Bundle.main.infoDictionary?["GIT_HASH"] as? String

        if let hash = gitHash, !hash.isEmpty {
            return "\(version) (\(build)) \(hash)"
        } else {
            return "\(version) (\(build))"
        }
    }
}

#Preview {
    SettingsView()
        .environmentObject(TrackerViewModel())
}
