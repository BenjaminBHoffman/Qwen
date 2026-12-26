// The Chat tab: what you and Qwen said, as it's said (decision 41), and where you type to Qwen (ChatInput, pinned under
// the transcript by the panel). The core holds the transcript, the last 200 messages of this session only, in memory,
// and never writes it anywhere (chat.py), so it's gone when Qwen quits. While you're speaking, your words so far show
// at the bottom, as the core hears them.
import QwenKit
import SwiftUI

struct ChatView: View {
    @ObservedObject var model: AppModel

    private var name: String { model.summary?.persona?.name ?? model.summary?.name ?? "Qwen" }
    private var messages: [ChatMessage] { model.chat?.messages ?? [] }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                SectionTitle("This session")
                Button("Clear") { model.clearChat() }
                    .controlSize(.small)
                    .disabled(messages.isEmpty)
            }
            Text("Kept only while Qwen is open: the last \(model.chat?.limit ?? 200) messages, in memory, never saved.")
                .font(.caption2).foregroundStyle(Theme.dim).fixedSize(horizontal: false, vertical: true)
            if messages.isEmpty {
                Text("Nothing yet. Say \"\(name), ...\" or type to it below.")
                    .font(.callout).foregroundStyle(Theme.dim)
            }
            ForEach(messages) { message in
                ChatBubble(message: message, name: name)
            }
            if model.streamState == "hearing" && !model.heard.isEmpty {
                HearingBubble(text: model.heard)
            }
            Color.clear.frame(height: 1).id(ChatView.end)
        }
        .onAppear { model.refresh(.chat) }
    }

    static let end = "chat-end"
}

/// Typing to Qwen: sent through the audio stream when it's up (so the answer is spoken too), else through the core's
/// API; either way it's a typed turn in the transcript.
struct ChatInput: View {
    @ObservedObject var model: AppModel
    @ObservedObject var form: ChatForm

    private var empty: Bool { form.typed.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }

    var body: some View {
        HStack(spacing: 8) {
            TextField("Type to Qwen", text: $form.typed)
                .hudField()
                .onSubmit { send() }
            Button("Send") { send() }
                .disabled(empty)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .background(Theme.well.opacity(0.6))
        .overlay(alignment: .top) {
            Rectangle().fill(Theme.line).frame(height: 1)
        }
    }

    private func send() {
        guard !empty else { return }
        model.send(form.typed)
        form.typed = ""
    }
}

/// What's being typed to Qwen (an object, not `@State`: see PersonaForm in PersonasView.swift).
final class ChatForm: ObservableObject {
    @Published var typed = ""
}

/// One message: yours on the right in amber, Qwen's on the left, with who, how, and when under it.
struct ChatBubble: View {
    let message: ChatMessage
    let name: String

    private var mine: Bool { message.who == "you" }

    private var caption: String {
        let who = mine ? "You" : name
        switch message.kind {
        case "typed": return "\(who), typed · \(message.time)"
        case "phone": return "\(who), from your phone · \(message.time)"
        case "update": return "\(who), an update · \(message.time)"
        default: return "\(who) · \(message.time)"
        }
    }

    var body: some View {
        HStack(alignment: .top, spacing: 0) {
            if mine {
                Spacer(minLength: 36)
            }
            VStack(alignment: mine ? .trailing : .leading, spacing: 3) {
                Text(message.text)
                    .font(.callout)
                    .foregroundStyle(message.kind == "update" ? Theme.gold : Theme.ink)
                    .multilineTextAlignment(mine ? .trailing : .leading)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
                    .padding(.horizontal, 9)
                    .padding(.vertical, 6)
                    .background(Rectangle().fill(mine ? Theme.amber.opacity(0.14) : Theme.well))
                    .overlay(Rectangle().strokeBorder(mine ? Theme.amber.opacity(0.55) : Theme.line, lineWidth: 1))
                Text(caption).font(Theme.mono(8.5)).foregroundStyle(Theme.dim)
            }
            if !mine {
                Spacer(minLength: 36)
            }
        }
    }
}

/// Your words so far, while you're still speaking.
struct HearingBubble: View {
    let text: String

    var body: some View {
        HStack(spacing: 0) {
            Spacer(minLength: 36)
            VStack(alignment: .trailing, spacing: 3) {
                Text(text)
                    .font(.callout)
                    .foregroundStyle(Theme.dim)
                    .multilineTextAlignment(.trailing)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.horizontal, 9)
                    .padding(.vertical, 6)
                    .overlay(Rectangle().strokeBorder(Theme.amber.opacity(0.35),
                                                      style: StrokeStyle(lineWidth: 1, dash: [3, 3])))
                Text("Hearing you...").font(Theme.mono(8.5)).foregroundStyle(Theme.dim)
            }
        }
    }
}
