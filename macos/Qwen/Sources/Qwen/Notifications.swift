// When Qwen asks something aloud and nobody answers within about twenty seconds, the core hands the app a notice
// (work/events.py), and the app posts it as a notification. Approvals get Approve and Decline buttons, which decide
// through the core exactly as the panel's buttons do.
import Foundation
import QwenKit
import UserNotifications

@MainActor
final class Notifications: NSObject, UNUserNotificationCenterDelegate {
    private let center = UNUserNotificationCenter.current()
    var onDecision: ((String, Bool) -> Void)?

    func start() {
        center.delegate = self
        let approve = UNNotificationAction(identifier: "approve", title: "Approve", options: [])
        let decline = UNNotificationAction(identifier: "decline", title: "Decline", options: [.destructive])
        let approval = UNNotificationCategory(identifier: "approval", actions: [approve, decline], intentIdentifiers: [],
                                              options: [])
        center.setNotificationCategories([approval])
        center.requestAuthorization(options: [.alert, .sound]) { _, _ in }
    }

    func post(_ notice: NoticeInfo, approval: ApprovalInfo?) {
        let content = UNMutableNotificationContent()
        content.title = notice.kind == "approval" ? "Qwen needs your okay" : "Qwen has a question"
        content.body = notice.text
        content.sound = .default
        if let approval = approval {
            content.categoryIdentifier = "approval"
            content.userInfo = ["approval": approval.id]
        }
        let request = UNNotificationRequest(identifier: "qwen-\(notice.id)", content: content, trigger: nil)
        center.add(request) { _ in }
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                            withCompletionHandler completionHandler: @escaping () -> Void) {
        let id = response.notification.request.content.userInfo["approval"] as? String
        let action = response.actionIdentifier
        Task { @MainActor in
            if let id = id, action == "approve" || action == "decline" {
                self.onDecision?(id, action == "approve")
            }
            completionHandler()
        }
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                            withCompletionHandler completionHandler:
                                                @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound])
    }
}
