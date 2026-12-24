// The Devices tab, in two halves: devices that talk to Qwen (your phone and PC, through Tailscale), and machines
// Qwen works on (the workbench VM, where it builds, and this Mac, which it touches only with your approval).
import AppKit
import QwenKit
import SwiftUI

struct DevicesView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Talk to Qwen from").font(.subheadline.weight(.semibold)).foregroundStyle(.secondary)
            if let devices = model.devices {
                Toggle("Remote access over Tailscale", isOn: Binding(get: { devices.remoteEnabled },
                                                                    set: { model.setRemote($0) }))
                if !devices.tailscale.problem.isEmpty {
                    Text(devices.tailscale.problem).font(.caption).foregroundStyle(.orange)
                } else if devices.remoteEnabled {
                    Text("On your phone or PC, open \(devices.address)").font(.caption).textSelection(.enabled)
                }
                if devices.remoteEnabled {
                    Button("Pair a device") { model.pair() }
                    if let pairing = model.pairing {
                        Card(tint: .blue) {
                            Text(pairing.code).font(.system(.title2, design: .monospaced).weight(.semibold))
                            Text("Enter it on the device within \(pairing.minutes) minutes.").font(.caption)
                        }
                    }
                }
                ForEach(devices.paired) { device in
                    HStack {
                        Image(systemName: device.kind == "bearer" ? "key" : "iphone")
                        VStack(alignment: .leading) {
                            Text(device.name).font(.callout)
                            Text("Last seen \(device.lastSeen ?? "never")").font(.caption2).foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button("Remove", role: .destructive) { model.removeDevice(device.name) }.controlSize(.small)
                    }
                }
                Divider()
                VoiceIDCard(model: model)
                Divider()
                Text("Qwen works on").font(.subheadline.weight(.semibold)).foregroundStyle(.secondary)
                ForEach(devices.targets) { target in
                    TargetRow(model: model, target: target)
                }
            } else {
                Text("Loading...").foregroundStyle(.secondary)
            }
        }
        .onAppear { model.refresh(.devices) }
    }
}

/// Voice ID: once enrolled, a spoken "yes" approves something only if it sounds like you. The app's buttons and
/// paired devices still work; a recording of you could pass, so it's an extra check, not the only one.
struct VoiceIDCard: View {
    @ObservedObject var model: AppModel
    @StateObject private var recorder = ClipRecorder()

    static let passage = "Every morning I check what Qwen built overnight, read the plan, and decide what comes next. "
        + "If something touches my Mac, it asks me first, and I answer in my own voice."

    var body: some View {
        Card(tint: .green) {
            HStack {
                Image(systemName: "waveform.badge.checkmark")
                Text("Your voice").font(.headline)
                Spacer()
                Text(model.voiceID?.enrolled == true ? "Voice ID on" : "Voice ID off").font(.caption)
                    .foregroundStyle(.secondary)
            }
            Text("With voice ID on, approving by voice works only in your voice. Buttons in the app still work.")
                .font(.caption).foregroundStyle(.secondary)
            if recorder.recording {
                Text("Read aloud (\(recorder.secondsLeft)s): \(Self.passage)").font(.callout)
            }
            HStack {
                Button(model.voiceID?.enrolled == true ? "Record again" : "Record 12 seconds") {
                    recorder.record(seconds: 12) { url in model.enrollVoice(file: url) }
                }
                .disabled(recorder.recording)
                if model.voiceID?.enrolled == true {
                    Button("Turn off", role: .destructive) { model.deleteVoiceprint() }
                }
            }
            .controlSize(.small)
            if !recorder.problem.isEmpty {
                Text(recorder.problem).font(.caption2).foregroundStyle(.orange)
            }
        }
    }
}

struct TargetRow: View {
    @ObservedObject var model: AppModel
    let target: TargetInfo

    var body: some View {
        Card(tint: target.kind == "mac" ? .orange : .teal) {
            HStack {
                Image(systemName: target.kind == "mac" ? "desktopcomputer" : "shippingbox")
                Text(target.name).font(.headline)
                Spacer()
                Text(target.state).font(.caption).foregroundStyle(.secondary)
            }
            if let detail = target.detail {
                Text(detail).font(.caption).foregroundStyle(.secondary)
            }
            if let problem = target.problem, !problem.isEmpty {
                Text(problem).font(.caption2).foregroundStyle(.orange)
            }
            if target.kind == "workbench" {
                HStack {
                    if target.state == "running" {
                        Button("Stop") { model.target(target.id, "stop") }
                    } else if target.state == "stopped" {
                        Button("Start") { model.target(target.id, "start") }
                    }
                    if let link = target.desktopUrl, let url = URL(string: link), !link.isEmpty {
                        Button("Watch its desktop") { NSWorkspace.shared.open(url) }
                    }
                }
                .controlSize(.small)
            } else {
                Picker("Approval", selection: Binding(
                    get: { target.approval == "asks once per project" ? "once_per_project" : "each_time" },
                    set: { model.setMacApproval($0) })) {
                    Text("Ask every time").tag("each_time")
                    Text("Ask once per project").tag("once_per_project")
                }
                .pickerStyle(.menu)
                .controlSize(.small)
            }
        }
    }
}
