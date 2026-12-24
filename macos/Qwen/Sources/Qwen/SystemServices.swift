// Notifications (Q-NOTE3, Q-SAFE3) and the Mac's location (Q-LOC1, Q-LOC2), from macOS.
//
// Notifications: the core hands each one to the app while it's connected (core/notify.py); the app shows it with
// UNUserNotificationCenter, which needs the app's bundle and a signature, ad hoc being enough (verified December 22,
// 2026; it crashes outside a bundle, so it's never touched there). An approval gets Approve, Decline, and Open;
// Approve and Decline answer through the voice server's /api/decide with the token, as a tap in the window does.
//
// Location: Core Location with NSLocationUsageDescription (macOS reads that key; When in Use and Always are the same
// there). The exact fix goes only to the core on this Mac; the town's name is asked of Apple with the coordinates
// rounded to about a kilometer. CLGeocoder is deprecated from macOS 26, but its replacement doesn't exist on 14.
import CoreLocation
import Foundation
import QwenKit
import UserNotifications

final class Notifications: NSObject, UNUserNotificationCenterDelegate {
    static let approvalCategory = "qwen.approval"
    private(set) var allowed = false
    var onAnswer: (@MainActor (String, Bool) -> Void)?
    var onOpen: (@MainActor () -> Void)?

    /// Notifications work only from the app's bundle (`./build.sh` makes one).
    var available: Bool { Bundle.main.bundleIdentifier != nil && Bundle.main.bundleURL.pathExtension == "app" }

    func setUp() {
        guard available else { return }
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        let approve = UNNotificationAction(identifier: "approve", title: "Approve", options: [.authenticationRequired])
        let decline = UNNotificationAction(identifier: "decline", title: "Decline", options: [.destructive])
        let open = UNNotificationAction(identifier: "open", title: "Open", options: [.foreground])
        center.setNotificationCategories([UNNotificationCategory(identifier: Notifications.approvalCategory,
                                                                 actions: [approve, decline, open],
                                                                 intentIdentifiers: [], options: [])])
        center.requestAuthorization(options: [.alert, .sound]) { [weak self] granted, _ in
            self?.allowed = granted
        }
    }

    /// Whether macOS still lets the app post them (the owner can turn them off in System Settings at any time).
    func refresh() {
        guard available else { return }
        UNUserNotificationCenter.current().getNotificationSettings { [weak self] settings in
            let status = settings.authorizationStatus
            self?.allowed = status == .authorized || status == .provisional
        }
    }

    func post(_ note: CoreNotification) {
        guard available else { return }
        let content = UNMutableNotificationContent()
        content.title = note.title
        content.body = note.message
        content.userInfo = ["target": note.target, "kind": note.kind]
        if note.urgent {
            content.sound = .default
        }
        if note.kind == "approval" && !note.target.isEmpty {
            content.categoryIdentifier = Notifications.approvalCategory
        }
        let request = UNNotificationRequest(identifier: "qwen.\(note.id)", content: content, trigger: nil)
        UNUserNotificationCenter.current().add(request) { _ in }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions)
                                    -> Void) {
        completionHandler([.banner, .list, .sound])
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        let target = response.notification.request.content.userInfo["target"] as? String ?? ""
        let action = response.actionIdentifier
        let answer = onAnswer
        let open = onOpen
        Task { @MainActor in
            if (action == "approve" || action == "decline") && !target.isEmpty {
                answer?(target, action == "approve")
            } else if action != UNNotificationDismissActionIdentifier {
                open?()
            }
        }
        completionHandler()
    }
}

final class LocationReporter: NSObject, CLLocationManagerDelegate {
    private let manager = CLLocationManager()
    private let geocoder = CLGeocoder()
    private var last: (Double, Double)?
    private(set) var state = "not asked yet"
    var onFix: (@MainActor (LocationReport) -> Void)?

    func start() {
        manager.desiredAccuracy = kCLLocationAccuracyKilometer
        manager.distanceFilter = 500
        manager.delegate = self
    }

    func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
        switch manager.authorizationStatus {
        case .notDetermined:
            state = "waiting for your answer"
            manager.requestWhenInUseAuthorization()
        case .authorizedAlways, .authorizedWhenInUse:
            state = "on"
            manager.startUpdatingLocation()
        default:
            state = "off: allow Qwen in System Settings > Privacy & Security > Location Services"
            manager.stopUpdatingLocation()
        }
    }

    func locationManager(_ manager: CLLocationManager, didUpdateLocations locations: [CLLocation]) {
        guard let location = locations.last else { return }
        let point = (location.coordinate.latitude, location.coordinate.longitude)
        guard Coordinates.moved(from: last, to: point) else { return }
        last = point
        let accuracy = location.horizontalAccuracy
        let rounded = CLLocation(latitude: Coordinates.rounded(point.0), longitude: Coordinates.rounded(point.1))
        let report = onFix
        geocoder.reverseGeocodeLocation(rounded) { placemarks, _ in
            let mark = placemarks?.first
            let place = Coordinates.placeName(locality: mark?.locality, area: mark?.administrativeArea,
                                              country: mark?.country)
            let fix = LocationReport(latitude: point.0, longitude: point.1, accuracy: accuracy, place: place)
            Task { @MainActor in
                report?(fix)
            }
        }
    }

    func locationManager(_ manager: CLLocationManager, didFailWithError error: Error) {
        state = "unavailable just now (\(error.localizedDescription))"
    }
}
