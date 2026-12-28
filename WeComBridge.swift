import ApplicationServices
import AppKit
import CoreGraphics
import CryptoKit
import Foundation

// MARK: - Data Models

struct PointJSON: Codable {
    let x: Double
    let y: Double
}

struct RectJSON: Codable {
    let x: Double
    let y: Double
    let width: Double
    let height: Double
}

struct AnchorsJSON: Codable {
    let emojiButton: PointJSON?
    let sendButton: PointJSON?
    let inputClickPoint: PointJSON?
}

struct SessionItemJSON: Codable {
    let name: String
    let lastMessage: String
    let lastSender: String?
    let time: String
    let unreadText: String?
    let clickPoint: PointJSON
    let relY: Double
}

struct ChatMessageJSON: Codable {
    let sender: String
    let content: String
    let isOutgoing: Bool
    let isAnnouncement: Bool
    let relX: Double
    let relY: Double
    let width: Double
    let height: Double
    let fingerprint: String
}

struct ActiveChatJSON: Codable {
    let title: String
    let isGroup: Bool
    let memberCount: Int?
    let latestAnnouncement: String?
    let groupMembers: [String]
}

struct SnapshotJSON: Codable {
    let ok: Bool
    let error: String?
    let pid: Int32?
    let trusted: Bool
    let minimized: Bool
    let hidden: Bool
    let timestamp: String
    let window: RectJSON?
    let anchors: AnchorsJSON?
    let activeChat: ActiveChatJSON?
    let sessions: [SessionItemJSON]
    let messages: [ChatMessageJSON]
}

struct WeComStateJSON: Codable {
    let running: Bool
    let pid: Int32?
    let hidden: Bool
    let minimized: Bool
    let windowCount: Int
    let dockBadge: String?
}

struct NotificationBannerJSON: Codable {
    let windowTitle: String
    let subrole: String
    let texts: [String]
    let combinedText: String
    let fingerprint: String
}

struct NotificationsSnapshotJSON: Codable {
    let ok: Bool
    let error: String?
    let trusted: Bool
    let timestamp: String
    let wecomState: WeComStateJSON
    let banners: [NotificationBannerJSON]
}

struct ActionResultJSON: Codable {
    let ok: Bool
    let action: String
    let detail: String
    let previousAppBundleId: String?
    let error: String?
}

// MARK: - AX Helpers

struct RawElement {
    let axElement: AXUIElement
    let role: String
    let title: String
    let value: String
    let desc: String
    let x: Double
    let y: Double
    let width: Double
    let height: Double
    let relX: Double
    let relY: Double
}

func axString(_ el: AXUIElement, _ attr: String) -> String {
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, attr as CFString, &ref) == .success,
          let val = ref else {
        return ""
    }
    if let str = val as? String {
        return str
    }
    return "\(val)"
}

func axBool(_ el: AXUIElement, _ attr: String) -> Bool {
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, attr as CFString, &ref) == .success,
          let val = ref else {
        return false
    }
    if let b = val as? Bool { return b }
    if let n = val as? NSNumber { return n.boolValue }
    return false
}

func axPoint(_ el: AXUIElement) -> CGPoint? {
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, kAXPositionAttribute as CFString, &ref) == .success,
          let val = ref else {
        return nil
    }
    var pt = CGPoint.zero
    if AXValueGetValue(val as! AXValue, .cgPoint, &pt) {
        return pt
    }
    return nil
}

func axSize(_ el: AXUIElement) -> CGSize? {
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, kAXSizeAttribute as CFString, &ref) == .success,
          let val = ref else {
        return nil
    }
    var sz = CGSize.zero
    if AXValueGetValue(val as! AXValue, .cgSize, &sz) {
        return sz
    }
    return nil
}

func axChildren(_ el: AXUIElement) -> [AXUIElement] {
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, kAXChildrenAttribute as CFString, &ref) == .success,
          let arr = ref as? [AXUIElement] else {
        return []
    }
    return arr
}

func sha256Short(_ text: String) -> String {
    let digest = SHA256.hash(data: Data(text.utf8))
    return digest.compactMap { String(format: "%02x", $0) }.joined().prefix(16).description
}

func findWeComApp() -> NSRunningApplication? {
    let bundleIds = ["com.tencent.WeWorkMacLocal", "com.tencent.WeWorkMac"]
    for bid in bundleIds {
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: bid).filter { !$0.isTerminated }
        if let app = apps.first {
            return app
        }
    }
    return NSWorkspace.shared.runningApplications.first {
        !$0.isTerminated && (
            ($0.localizedName?.contains("企业微信") == true) ||
            ($0.executableURL?.lastPathComponent == "UniWeCom")
        )
    }
}

func isTimestampLike(_ text: String) -> Bool {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed == "以下为新消息" || trimmed == "以上为历史消息" {
        return true
    }
    let pattern = #"^(昨天|今天|前天|星期[一二三四五六日天]|\d{1,2}月\d{1,2}日|\d{4}年\d{1,2}月\d{1,2}日)?\s*(上午|下午|凌晨|晚上)?\s*\d{1,2}:\d{2}$"#
    return trimmed.range(of: pattern, options: .regularExpression) != nil
}

private var headerWidthCache: [String: Double] = [:]
private let cachedHeaderFont: NSFont = NSFont.systemFont(ofSize: 18.0)

func measureHeaderTitleWidth(_ text: String) -> Double {
    if let cached = headerWidthCache[text] {
        return cached
    }
    let size = (text as NSString).size(withAttributes: [.font: cachedHeaderFont])
    let w = Double(size.width)
    if headerWidthCache.count > 512 {
        headerWidthCache.removeAll(keepingCapacity: true)
    }
    headerWidthCache[text] = w
    return w
}

func readWeComDockBadge() -> String? {
    guard let dock = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.dock").first else {
        return nil
    }
    let axDock = AXUIElementCreateApplication(dock.processIdentifier)
    for list in axChildren(axDock) {
        for item in axChildren(list) {
            let title = axString(item, kAXTitleAttribute)
            if title.contains("企业微信") {
                let badge = axString(item, "AXStatusLabel").trimmingCharacters(in: .whitespacesAndNewlines)
                return badge.isEmpty ? nil : badge
            }
        }
    }
    return nil
}

func readWeComState() -> WeComStateJSON {
    let badge = readWeComDockBadge()
    guard let app = findWeComApp() else {
        return WeComStateJSON(running: false, pid: nil, hidden: false, minimized: false, windowCount: 0, dockBadge: badge)
    }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    var winRef: CFTypeRef?
    var wins: [AXUIElement] = []
    if AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &winRef) == .success,
       let w = winRef as? [AXUIElement] {
        wins = w
    }
    let isMinimized = !wins.isEmpty && wins.allSatisfy { axBool($0, kAXMinimizedAttribute) }
    return WeComStateJSON(
        running: true,
        pid: app.processIdentifier,
        hidden: app.isHidden,
        minimized: isMinimized,
        windowCount: wins.count,
        dockBadge: badge
    )
}

// MARK: - Notification Center Banner Scanner

private let bannerChromeNoise = Set([
    "通知中心", "Notification Center", "关闭", "Close", "选项", "Options",
    "清除", "Clear", "显示更少", "Show Less", "回复", "Reply"
])

func collectBannerTexts(_ el: AXUIElement, depth: Int, out: inout [String], foundSubrole: inout String) {
    if depth > 10 { return }
    let role = axString(el, kAXRoleAttribute)
    let subrole = axString(el, kAXSubroleAttribute)
    if subrole.contains("NotificationCenter") && foundSubrole.isEmpty {
        foundSubrole = subrole
    }

    let candidates: [String]
    if role == "AXStaticText" {
        candidates = [axString(el, kAXValueAttribute), axString(el, kAXTitleAttribute), axString(el, kAXDescriptionAttribute)]
    } else if role == "AXGroup" || role == "AXButton" || role == "AXWindow" {
        candidates = [axString(el, kAXTitleAttribute), axString(el, kAXDescriptionAttribute)]
    } else {
        candidates = []
    }

    for raw in candidates {
        let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if !s.isEmpty && !bannerChromeNoise.contains(s) && !out.contains(s) {
            out.append(s)
        }
    }

    for child in axChildren(el) {
        collectBannerTexts(child, depth: depth + 1, out: &out, foundSubrole: &foundSubrole)
    }
}

func collectCardStaticTexts(_ el: AXUIElement, depth: Int, out: inout [String]) {
    if depth > 8 { return }
    let role = axString(el, kAXRoleAttribute)
    if role == "AXStaticText" {
        let val = axString(el, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines)
        let title = axString(el, kAXTitleAttribute).trimmingCharacters(in: .whitespacesAndNewlines)
        let picked = !val.isEmpty ? val : title
        if !picked.isEmpty && !bannerChromeNoise.contains(picked) && !out.contains(picked) {
            out.append(picked)
        }
        return
    }
    for child in axChildren(el) {
        collectCardStaticTexts(child, depth: depth + 1, out: &out)
    }
}

@discardableResult
func findNotificationBannerCards(_ el: AXUIElement, depth: Int, out: inout [(AXUIElement, String)]) -> Bool {
    if depth > 12 { return false }
    var foundInDescendants = false
    for child in axChildren(el) {
        if findNotificationBannerCards(child, depth: depth + 1, out: &out) {
            foundInDescendants = true
        }
    }
    if foundInDescendants {
        return true
    }
    let subrole = axString(el, kAXSubroleAttribute)
    if subrole.contains("NotificationCenterBanner") || subrole.contains("NotificationCenterAlert") {
        out.append((el, subrole))
        return true
    }
    return false
}

func isDesktopWidgetWindow(_ win: AXUIElement, title: String) -> Bool {
    // macOS desktop widgets live inside NotificationCenter as AXUnknown windows with short widget titles (月/天气预报/列表/时钟等)
    let knownWidgets = Set(["月", "天气预报", "列表", "时钟", "电池", "日历", "提醒事项", "股市", "播客", "备忘录", "照片"])
    if knownWidgets.contains(title) {
        return true
    }
    let winSubrole = axString(win, kAXSubroleAttribute)
    // On macOS 15/26/27, live notification banners sit inside a full-screen AXSystemDialog window titled "Notification Center"
    if winSubrole == "AXSystemDialog" || title == "Notification Center" || title == "通知中心" {
        return false
    }
    if let sz = axSize(win) {
        // Legacy fallback only: ignore giant non-dialog windows
        if sz.width > 500 && sz.height > 500 {
            return true
        }
    }
    return false
}

func captureNotifications() -> NotificationsSnapshotJSON {
    let trusted = AXIsProcessTrusted()
    let nowISO = ISO8601DateFormatter().string(from: Date())
    let state = readWeComState()

    guard trusted else {
        return NotificationsSnapshotJSON(
            ok: false,
            error: "Accessibility permission (AXIsProcessTrusted) is false.",
            trusted: false,
            timestamp: nowISO,
            wecomState: state,
            banners: []
        )
    }

    guard let nc = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.notificationcenterui").first else {
        return NotificationsSnapshotJSON(
            ok: true,
            error: nil,
            trusted: true,
            timestamp: nowISO,
            wecomState: state,
            banners: []
        )
    }

    let axNC = AXUIElementCreateApplication(nc.processIdentifier)
    var winsRef: CFTypeRef?
    var banners: [NotificationBannerJSON] = []
    var seenFps = Set<String>()

    if AXUIElementCopyAttributeValue(axNC, kAXWindowsAttribute as CFString, &winsRef) == .success,
       let wins = winsRef as? [AXUIElement] {
        for w in wins {
            let winTitle = axString(w, kAXTitleAttribute)
            let winSubrole = axString(w, kAXSubroleAttribute)
            if isDesktopWidgetWindow(w, title: winTitle) {
                continue
            }

            // Modern macOS (Sequoia / macOS 26-27): banners are AXNotificationCenterBanner / Alert cards
            // hosted inside the full-screen AXSystemDialog "Notification Center" overlay window.
            var cards: [(AXUIElement, String)] = []
            findNotificationBannerCards(w, depth: 0, out: &cards)

            if !cards.isEmpty {
                for (card, cardSubrole) in cards {
                    var texts: [String] = []
                    collectCardStaticTexts(card, depth: 0, out: &texts)
                    if texts.isEmpty {
                        var fallbackSubrole = cardSubrole
                        collectBannerTexts(card, depth: 0, out: &texts, foundSubrole: &fallbackSubrole)
                    }
                    if texts.isEmpty { continue }

                    let joined = texts.joined(separator: " | ")
                    let fp = sha256Short("banner|\(joined)")
                    if seenFps.contains(fp) { continue }
                    seenFps.insert(fp)

                    banners.append(NotificationBannerJSON(
                        windowTitle: winTitle,
                        subrole: cardSubrole,
                        texts: texts,
                        combinedText: joined,
                        fingerprint: fp
                    ))
                }
                continue
            }

            // Legacy macOS fallback: standalone small banner window without nested NotificationCenterBanner card
            if winSubrole == "AXSystemDialog" || winTitle == "Notification Center" || winTitle == "通知中心" {
                continue
            }
            var texts: [String] = []
            var subrole = winSubrole
            collectBannerTexts(w, depth: 0, out: &texts, foundSubrole: &subrole)
            if texts.isEmpty { continue }

            // Extra safety check: skip widget windows whose extracted text is clearly desktop widget content
            let joined = texts.joined(separator: " | ")
            if subrole.isEmpty && (joined.contains("每小时天气预报") || joined.contains("提醒事项")) {
                continue
            }

            let fp = sha256Short("banner|\(joined)")
            if seenFps.contains(fp) { continue }
            seenFps.insert(fp)

            banners.append(NotificationBannerJSON(
                windowTitle: winTitle,
                subrole: subrole,
                texts: texts,
                combinedText: joined,
                fingerprint: fp
            ))
        }
    }

    return NotificationsSnapshotJSON(
        ok: true,
        error: nil,
        trusted: true,
        timestamp: nowISO,
        wecomState: state,
        banners: banners
    )
}

// MARK: - Snapshot Builder

func captureSnapshot() -> (SnapshotJSON, AXUIElement?) {
    let trusted = AXIsProcessTrusted()
    let nowISO = ISO8601DateFormatter().string(from: Date())

    guard trusted else {
        return (SnapshotJSON(
            ok: false,
            error: "Accessibility permission (AXIsProcessTrusted) is false. Enable in System Settings -> Privacy & Security -> Accessibility.",
            pid: nil,
            trusted: false,
            minimized: false,
            hidden: false,
            timestamp: nowISO,
            window: nil,
            anchors: nil,
            activeChat: nil,
            sessions: [],
            messages: []
        ), nil)
    }

    guard let app = findWeComApp() else {
        return (SnapshotJSON(
            ok: false,
            error: "WeCom (UniWeCom / 企业微信) is not running.",
            pid: nil,
            trusted: true,
            minimized: false,
            hidden: false,
            timestamp: nowISO,
            window: nil,
            anchors: nil,
            activeChat: nil,
            sessions: [],
            messages: []
        ), nil)
    }

    let pid = app.processIdentifier
    let isHidden = app.isHidden
    let axApp = AXUIElementCreateApplication(pid)

    var winRef: CFTypeRef?
    guard AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &winRef) == .success,
          let windows = winRef as? [AXUIElement],
          !windows.isEmpty else {
        return (SnapshotJSON(
            ok: false,
            error: "No accessible AXWindow found for UniWeCom (window is closed to tray).",
            pid: pid,
            trusted: true,
            minimized: false,
            hidden: isHidden,
            timestamp: nowISO,
            window: nil,
            anchors: nil,
            activeChat: nil,
            sessions: [],
            messages: []
        ), nil)
    }

    // Pick largest window (note: AXUIElement STILL exposes full children even when minimized or hidden!)
    let mainWin = windows.max { a, b in
        let sa = axSize(a) ?? .zero
        let sb = axSize(b) ?? .zero
        return (sa.width * sa.height) < (sb.width * sb.height)
    } ?? windows[0]

    let isMinimized = axBool(mainWin, kAXMinimizedAttribute)

    let winPos = axPoint(mainWin) ?? .zero
    let winSize = axSize(mainWin) ?? .zero
    let winRect = RectJSON(
        x: Double(winPos.x),
        y: Double(winPos.y),
        width: Double(winSize.width),
        height: Double(winSize.height)
    )

    let rawChildren: [RawElement] = axChildren(mainWin).compactMap { child in
        guard let pos = axPoint(child), let sz = axSize(child) else { return nil }
        return RawElement(
            axElement: child,
            role: axString(child, kAXRoleAttribute),
            title: axString(child, kAXTitleAttribute),
            value: axString(child, kAXValueAttribute),
            desc: axString(child, kAXDescriptionAttribute),
            x: Double(pos.x),
            y: Double(pos.y),
            width: Double(sz.width),
            height: Double(sz.height),
            relX: Double(pos.x - winPos.x),
            relY: Double(pos.y - winPos.y)
        )
    }

    // 1. Locate semantic anchors: "表情" button and "发送(S)" button
    var emojiAnchor: PointJSON? = nil
    var emojiRelY: Double = Double(winSize.height) - 199.0
    var emojiRelX: Double = 322.0

    if let emojiBtn = rawChildren.first(where: { $0.role == "AXButton" && $0.desc == "表情" }) {
        emojiAnchor = PointJSON(x: emojiBtn.x + emojiBtn.width / 2.0, y: emojiBtn.y + emojiBtn.height / 2.0)
        emojiRelX = emojiBtn.relX
        emojiRelY = emojiBtn.relY
    }

    var sendAnchor: PointJSON? = nil
    var sendButtonElement: AXUIElement? = nil
    var sendRelX: Double = Double(winSize.width) - 276.0

    for item in rawChildren {
        if item.role == "AXStaticText" && item.value.contains("发送") {
            sendAnchor = PointJSON(x: item.x + item.width / 2.0, y: item.y + item.height / 2.0)
            sendRelX = item.relX
        } else if item.role == "AXButton" && item.relY > emojiRelY {
            let subTexts = axChildren(item.axElement).map { axString($0, kAXValueAttribute) }
            if subTexts.contains(where: { $0.contains("发送") }) {
                sendAnchor = PointJSON(x: item.x + item.width / 2.0, y: item.y + item.height / 2.0)
                sendButtonElement = item.axElement
                sendRelX = item.relX
            }
        }
    }

    let inputClickPoint = PointJSON(
        x: Double(winPos.x) + emojiRelX + 40.0,
        y: Double(winPos.y) + emojiRelY + 48.0
    )

    let anchors = AnchorsJSON(
        emojiButton: emojiAnchor,
        sendButton: sendAnchor,
        inputClickPoint: inputClickPoint
    )

    // 2. Left sidebar session list (adapts dynamically to widened sidebar via emojiRelX)
    let sidebarRightEdge = max(300.0, emojiRelX - 32.0)
    let msgZoneLeft = max(305.0, emojiRelX - 24.0)

    let sessionAvatars = rawChildren.filter {
        $0.role == "AXImage" &&
        $0.relX >= 60 && $0.relX <= 110 &&
        $0.relY >= 55 &&
        abs($0.width - 40.0) <= 6.0 && abs($0.height - 40.0) <= 6.0
    }.sorted { $0.relY < $1.relY }

    var sessions: [SessionItemJSON] = []
    for avatar in sessionAvatars {
        let rowTexts = rawChildren.filter {
            $0.role == "AXStaticText" &&
            $0.relX >= 70 && $0.relX <= sidebarRightEdge &&
            $0.relY >= avatar.relY - 8.0 && $0.relY <= avatar.relY + 46.0 &&
            !$0.value.isEmpty
        }

        let topLeftTexts = rowTexts.filter { $0.relX >= 115 && $0.relX < sidebarRightEdge - 75.0 && $0.relY < avatar.relY + 16.0 }
            .sorted { $0.relX < $1.relX }
        let bottomLeftTexts = rowTexts.filter { $0.relX >= 115 && $0.relX < sidebarRightEdge - 65.0 && $0.relY >= avatar.relY + 16.0 }
            .sorted { $0.relX < $1.relX }
        let rightTimeTexts = rowTexts.filter { $0.relX >= sidebarRightEdge - 80.0 && $0.relY >= avatar.relY - 4.0 }
            .sorted { $0.relX > $1.relX }
        let badgeTexts = rowTexts.filter { $0.relX < 115 }

        let sessionName = topLeftTexts.first?.value ?? ""
        let lastMsg = bottomLeftTexts.first?.value ?? ""
        let timeStr = rightTimeTexts.first?.value ?? ""
        let badge = badgeTexts.first?.value

        var lastSender: String? = nil
        if let colonRange = lastMsg.range(of: ": ") {
            lastSender = String(lastMsg[..<colonRange.lowerBound])
        }

        if !sessionName.isEmpty {
            sessions.append(SessionItemJSON(
                name: sessionName,
                lastMessage: lastMsg,
                lastSender: lastSender,
                time: timeStr,
                unreadText: badge,
                clickPoint: PointJSON(x: avatar.x + 80.0, y: avatar.y + 20.0),
                relY: avatar.relY
            ))
        }
    }

    // 3. Right sidebar: separate latest group announcement and group member list
    let rightPaneEdge = sendRelX + 70.0
    var memberCount: Int? = nil
    var latestAnnouncement: String? = nil
    var groupMembers: [String] = []

    let rightTexts = rawChildren.filter {
        $0.role == "AXStaticText" &&
        $0.relX >= rightPaneEdge &&
        $0.relY >= 55 &&
        !$0.value.isEmpty
    }.sorted { $0.relY < $1.relY }

    var inAnnouncementSection = false
    var inMembersSection = false
    var announcementLines: [String] = []

    for rt in rightTexts {
        if rt.value == "群公告" {
            inAnnouncementSection = true
            inMembersSection = false
            continue
        }
        if rt.value.contains("群成员") {
            inAnnouncementSection = false
            inMembersSection = true
            let digits = rt.value.components(separatedBy: CharacterSet.decimalDigits.inverted).joined()
            if let cnt = Int(digits) {
                memberCount = cnt
            }
            continue
        }
        if inAnnouncementSection {
            announcementLines.append(rt.value)
        } else if inMembersSection {
            if rt.value != "群主" && rt.value != "管理员" && rt.relX <= rightPaneEdge + 80.0 {
                groupMembers.append(rt.value)
            }
        }
    }
    if !announcementLines.isEmpty {
        latestAnnouncement = announcementLines.joined(separator: "\n")
    }

    // 4. Active chat message stream (relX >= msgZoneLeft, relY in 56 ..< emojiRelY - 8)
    let msgZoneTop = 56.0
    let msgZoneBottom = emojiRelY - 8.0
    let chatRightEdge = sendRelX + 60.0

    let msgZoneTexts = rawChildren.filter {
        $0.role == "AXStaticText" &&
        $0.relX >= msgZoneLeft && $0.relX <= chatRightEdge &&
        $0.relY >= msgZoneTop && $0.relY <= msgZoneBottom &&
        !$0.value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }.sorted {
        if abs($0.relY - $1.relY) > 3.0 {
            return $0.relY < $1.relY
        }
        return $0.relX < $1.relX
    }

    let msgZoneAvatars = rawChildren.filter {
        $0.role == "AXImage" &&
        $0.relX >= msgZoneLeft - 25.0 && $0.relX <= chatRightEdge &&
        $0.relY >= msgZoneTop && $0.relY <= msgZoneBottom &&
        $0.width >= 28 && $0.width <= 46
    }

    var senderLabels: [RawElement] = []
    var contentCandidates: [RawElement] = []

    for item in msgZoneTexts {
        if isTimestampLike(item.value) && item.height <= 20 && item.relX > msgZoneLeft + 140.0 {
            continue
        }
        let isQuotedSnippet = item.relX >= emojiRelX + 18.0 && item.relX <= emojiRelX + 43.0 && item.height <= 19.0 && msgZoneTexts.contains { other in
            other.relY > item.relY && other.relY <= item.relY + 48.0 &&
            other.relX >= emojiRelX + 3.0 && other.relX <= emojiRelX + 16.0 && other.height >= 20.0
        }
        if isQuotedSnippet {
            continue
        }

        let hasBubbleBelow = msgZoneTexts.contains { other in
            other.relY > item.relY + 12.0 &&
            other.relY <= item.relY + 42.0 &&
            abs(other.relX - item.relX) <= 30.0
        }
        if item.value != "群公告" && item.relX >= msgZoneLeft && item.relX <= msgZoneLeft + 105.0 && item.height <= 17.0 && hasBubbleBelow {
            senderLabels.append(item)
        } else {
            contentCandidates.append(item)
        }
    }

    struct ParsedBubble {
        let sender: String
        let content: String
        let isOutgoing: Bool
        let isAnnouncement: Bool
        let el: RawElement
    }

    let cleanLatestAnnouncement = (latestAnnouncement ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    var tempMessages: [ParsedBubble] = []
    var consumedIndices = Set<Int>()
    var idx = 0
    while idx < contentCandidates.count {
        if consumedIndices.contains(idx) {
            idx += 1
            continue
        }
        let bubble = contentCandidates[idx]
        if isTimestampLike(bubble.value) && bubble.height <= 18.0 {
            idx += 1
            continue
        }

        let matchedSender = senderLabels.last {
            $0.relY < bubble.relY && (bubble.relY - $0.relY) <= 42.0
        }
        let hasRightAvatar = msgZoneAvatars.contains {
            $0.relX > (emojiRelX + 450.0) && abs($0.relY - bubble.relY) <= 45.0
        }
        let isIncomingLeft = (bubble.relX <= emojiRelX + 95.0) && !hasRightAvatar
        let isOutgoing = !isIncomingLeft
        let senderName = matchedSender?.value ?? (isOutgoing ? "我" : "")

        if bubble.value == "群公告" && !isOutgoing {
            let maxLook = min(contentCandidates.count - 1, idx + 3)
            var matchedBodyIdx: Int? = nil
            if idx + 1 <= maxLook {
                for j in (idx + 1)...maxLook {
                    if consumedIndices.contains(j) { continue }
                    let nextBubble = contentCandidates[j]
                    let sameCol = abs(nextBubble.relX - bubble.relX) <= 28.0
                    let closeBelow = (nextBubble.relY > bubble.relY) && (nextBubble.relY - bubble.relY <= 95.0)
                    if sameCol && closeBelow {
                        matchedBodyIdx = j
                        break
                    }
                }
            }
            if let bodyIdx = matchedBodyIdx {
                let nextBubble = contentCandidates[bodyIdx]
                let annSender = !senderName.isEmpty ? senderName : (
                    senderLabels.last { $0.relY < nextBubble.relY && (nextBubble.relY - $0.relY) <= 115.0 }?.value ?? ""
                )
                consumedIndices.insert(bodyIdx)
                tempMessages.append(ParsedBubble(
                    sender: annSender,
                    content: nextBubble.value.hasPrefix("【群公告】") ? nextBubble.value : "【群公告】" + nextBubble.value,
                    isOutgoing: false,
                    isAnnouncement: true,
                    el: nextBubble
                ))
                idx += 1
                continue
            }
        }

        // Corroborate against right-sidebar latestAnnouncement when the 群公告 header was scrolled/clipped out
        let cleanVal = bubble.value.trimmingCharacters(in: .whitespacesAndNewlines)
        let matchesLatestAnn = !isOutgoing && !cleanLatestAnnouncement.isEmpty && (cleanVal == cleanLatestAnnouncement)
        if matchesLatestAnn {
            let annSender = !senderName.isEmpty ? senderName : (
                senderLabels.last { $0.relY < bubble.relY && (bubble.relY - $0.relY) <= 115.0 }?.value ?? ""
            )
            tempMessages.append(ParsedBubble(
                sender: annSender,
                content: bubble.value.hasPrefix("【群公告】") ? bubble.value : "【群公告】" + bubble.value,
                isOutgoing: false,
                isAnnouncement: true,
                el: bubble
            ))
            idx += 1
            continue
        }

        tempMessages.append(ParsedBubble(
            sender: senderName,
            content: bubble.value,
            isOutgoing: isOutgoing,
            isAnnouncement: false,
            el: bubble
        ))
        idx += 1
    }

    // 5. Determine Active Chat Title using corroborated width + message content matching
    //    NEVER blindly guess by header width alone when visible messages contradict the candidate session.
    let isGroupChat = (memberCount != nil) || !groupMembers.isEmpty || senderLabels.count >= 1
    let headerField = rawChildren.first {
        $0.role == "AXTextField" &&
        $0.relX >= msgZoneLeft - 20.0 && $0.relX <= msgZoneLeft + 150.0 &&
        $0.relY >= 10 && $0.relY <= 52
    }
    let explicitHeaderTitle = headerField?.value.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    var resolvedTitle = explicitHeaderTitle

    func normalizePreviewText(_ raw: String) -> String {
        var t = raw
            .replacingOccurrences(of: "【群公告】", with: "")
            .replacingOccurrences(of: "[群公告]", with: "")
            .replacingOccurrences(of: "\u{fffc}", with: "")
            .replacingOccurrences(of: "\n", with: " ")
        // Strip bracketed WeCom emoji/media tags like [玫瑰], [强], [表情]
        if let regex = try? NSRegularExpression(pattern: "\\[[^\\]]{1,8}\\]", options: []) {
            t = regex.stringByReplacingMatches(in: t, options: [], range: NSRange(t.startIndex..., in: t), withTemplate: "")
        }
        return t.components(separatedBy: .whitespacesAndNewlines).filter { !$0.isEmpty }.joined()
    }

    if resolvedTitle.isEmpty, !sessions.isEmpty {
        let headerWidth = headerField?.width ?? 0.0
        let recentBubbles = Array(tempMessages.suffix(6))
        var recentCleanTexts = recentBubbles.map { normalizePreviewText($0.content) }.filter { !$0.isEmpty }
        if !cleanLatestAnnouncement.isEmpty {
            let normAnn = normalizePreviewText(cleanLatestAnnouncement)
            if !normAnn.isEmpty {
                recentCleanTexts.append(normAnn)
            }
        }
        let mediaOnlyPreviews: Set<String> = ["[图片]", "[表情]", "[语音]", "[视频]", "[文件]", "[聊天记录]", "[动画表情]", "[链接]", "[位置]", "[小程序]"]

        var bestSession: SessionItemJSON? = nil
        var bestScore = -1
        var bestContentMatched = false
        var bestWidthDiff = 9999.0

        // Count how many sessions have headerWidth within 6px to detect ambiguous same-length names
        let nearWidthCount: Int = headerWidth > 0 ? sessions.filter {
            abs(measureHeaderTitleWidth($0.name) - headerWidth) <= 6.0
        }.count : 0

        for s in sessions {
            // Type consistency check: a DM chat has no groupMembers/memberCount/senderLabels,
            // whereas a group session preview almost always has "sender: body"
            let previewLooksLikeGroup = (s.lastSender != nil) || s.lastMessage.contains("加入了群聊")
            if !isGroupChat && previewLooksLikeGroup {
                continue
            }

            let widthDiff = headerWidth > 0 ? abs(measureHeaderTitleWidth(s.name) - headerWidth) : 9999.0
            var score = 0
            if headerWidth > 0 {
                if widthDiff <= 3.5 {
                    score += 100
                } else if widthDiff <= 12.0 {
                    score += 45
                }
            }

            // Strip "sender: " prefix from sidebar preview to compare body against recent visible bubbles
            var previewBody = s.lastMessage
            if let colonRange = previewBody.range(of: ": ") {
                previewBody = String(previewBody[colonRange.upperBound...])
            }
            let rawPreviewBodyTrimmed = previewBody.trimmingCharacters(in: .whitespacesAndNewlines)
            let cleanPreviewBody = normalizePreviewText(previewBody)
            let isMediaOnlyPreview = rawPreviewBodyTrimmed.isEmpty || mediaOnlyPreviews.contains(rawPreviewBodyTrimmed) || cleanPreviewBody.isEmpty

            var contentMatched = false
            if !cleanPreviewBody.isEmpty {
                let previewHead = String(cleanPreviewBody.prefix(12))
                for bubbleClean in recentCleanTexts {
                    let bubbleHead = String(bubbleClean.prefix(12))
                    if bubbleClean == cleanPreviewBody ||
                       (previewHead.count >= 4 && bubbleClean.contains(previewHead)) ||
                       (bubbleHead.count >= 4 && cleanPreviewBody.contains(bubbleHead)) {
                        contentMatched = true
                        break
                    }
                }
            } else if isMediaOnlyPreview && !recentBubbles.isEmpty {
                // Media-only preview (e.g. [图片]/[表情]) cannot contradict text; corroborate via sender if present
                if let ls = s.lastSender, !ls.isEmpty, recentBubbles.contains(where: { $0.sender == ls }) {
                    contentMatched = true
                }
            }

            if contentMatched {
                score += 60
            }
            if let lm = recentBubbles.last, !lm.sender.isEmpty && s.lastSender == lm.sender {
                score += 25
            }

            // Strict anti-misidentification gate:
            // If preview has real text AND active chat has real text bubbles, but NONE matched,
            // refuse width-only guessing (prevents confusing two same-length groups/DMs!),
            // UNLESS the chat viewport shows a "条新消息" jump badge (proving viewport is scrolled
            // above the latest preview) AND width match is strictly unique across all sessions.
            let hasUnreadJumpBadge = recentBubbles.contains { $0.content.contains("条新消息") }
            let contradictedByText = !contentMatched && !isMediaOnlyPreview && !recentCleanTexts.isEmpty
            if contradictedByText && !(hasUnreadJumpBadge && isGroupChat && widthDiff <= 3.5 && nearWidthCount == 1) {
                continue
            }
            // If not contentMatched, only accept a unique exact width match (no ambiguity)
            if !contentMatched && (widthDiff > 3.5 || nearWidthCount != 1) {
                continue
            }

            if score > bestScore {
                bestScore = score
                bestSession = s
                bestContentMatched = contentMatched
                bestWidthDiff = widthDiff
            }
        }

        if let winner = bestSession {
            if bestContentMatched && (headerWidth == 0 || bestWidthDiff <= 12.0) {
                resolvedTitle = winner.name
            } else if !bestContentMatched && bestWidthDiff <= 3.5 && nearWidthCount == 1 && bestScore >= 100 {
                resolvedTitle = winner.name
            }
        }
    }

    let activeChat = ActiveChatJSON(
        title: resolvedTitle,
        isGroup: isGroupChat,
        memberCount: memberCount,
        latestAnnouncement: latestAnnouncement,
        groupMembers: groupMembers
    )

    var messages: [ChatMessageJSON] = []
    for item in tempMessages {
        let finalSender = item.sender.isEmpty ? (item.isOutgoing ? "我" : resolvedTitle) : item.sender
        let fp = sha256Short("\(resolvedTitle)|\(finalSender)|\(item.isOutgoing ? "out" : "in")|\(item.content)")
        messages.append(ChatMessageJSON(
            sender: finalSender,
            content: item.content,
            isOutgoing: item.isOutgoing,
            isAnnouncement: item.isAnnouncement,
            relX: item.el.relX,
            relY: item.el.relY,
            width: item.el.width,
            height: item.el.height,
            fingerprint: fp
        ))
    }

    let snapshot = SnapshotJSON(
        ok: true,
        error: nil,
        pid: pid,
        trusted: true,
        minimized: isMinimized,
        hidden: isHidden,
        timestamp: nowISO,
        window: winRect,
        anchors: anchors,
        activeChat: activeChat,
        sessions: sessions,
        messages: messages
    )
    return (snapshot, sendButtonElement)
}

// MARK: - UI Interaction Helpers (Non-Intrusive CGEvent + Pasteboard)

func postMouseClick(at point: CGPoint) {
    let source = CGEventSource(stateID: .hidSystemState)
    if let move = CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: .left),
       let down = CGEvent(mouseEventSource: source, mouseType: .leftMouseDown, mouseCursorPosition: point, mouseButton: .left),
       let up = CGEvent(mouseEventSource: source, mouseType: .leftMouseUp, mouseCursorPosition: point, mouseButton: .left) {
        move.post(tap: .cghidEventTap)
        usleep(8_000)
        down.post(tap: .cghidEventTap)
        usleep(12_000)
        up.post(tap: .cghidEventTap)
    }
}

func postCommandKey(_ keyCode: CGKeyCode) {
    let source = CGEventSource(stateID: .hidSystemState)
    if let keyDown = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: true),
       let keyUp = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: false) {
        keyDown.flags = .maskCommand
        keyUp.flags = .maskCommand
        keyDown.post(tap: .cghidEventTap)
        usleep(12_000)
        keyUp.post(tap: .cghidEventTap)
    }
}

func postCommandA() { postCommandKey(0) }
func postCommandV() { postCommandKey(9) }

func raiseWeComWindows(_ app: NSRunningApplication) {
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    var winRef: CFTypeRef?
    if AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &winRef) == .success,
       let wins = winRef as? [AXUIElement] {
        for w in wins {
            if axBool(w, kAXMinimizedAttribute) {
                AXUIElementSetAttributeValue(w, kAXMinimizedAttribute as CFString, kCFBooleanFalse)
            }
            AXUIElementPerformAction(w, kAXRaiseAction as CFString)
        }
    }
}

func isWeComFrontmost(_ app: NSRunningApplication) -> Bool {
    RunLoop.current.run(mode: .default, before: Date(timeIntervalSinceNow: 0.002))
    return NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier
}

func activateWeCom() -> Bool {
    guard let app = findWeComApp() else { return false }
    _ = app.unhide()
    raiseWeComWindows(app)
    _ = app.activate()
    for _ in 0..<2 {
        if isWeComFrontmost(app) {
            usleep(20_000)
            return true
        }
        usleep(15_000)
    }

    // Fallback: macOS 14+ often ignores cooperative app.activate() from a background daemon.
    // `/usr/bin/open -a` reliably brings the window to front across apps and Spaces.
    let appPath = app.bundleURL?.path ?? "/Applications/企业微信.app"
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/bin/open")
    proc.arguments = ["-a", appPath]
    try? proc.run()
    proc.waitUntilExit()
    raiseWeComWindows(app)
    _ = app.activate()

    for _ in 0..<15 {
        if isWeComFrontmost(app) {
            usleep(20_000)
            return true
        }
        usleep(15_000)
    }
    return isWeComFrontmost(app)
}

func wakeWeCom() -> ActionResultJSON {
    let prevBundleId = NSWorkspace.shared.frontmostApplication?.bundleIdentifier
    guard let app = findWeComApp() else {
        return ActionResultJSON(
            ok: false,
            action: "wake",
            detail: "",
            previousAppBundleId: prevBundleId,
            error: "WeCom (UniWeCom / 企业微信) is not running."
        )
    }

    // 1. Unminimize any minimized AXWindow
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    var didUnminimize = false
    let wakeStartNs = DispatchTime.now().uptimeNanoseconds
    var winRef: CFTypeRef?
    if AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &winRef) == .success,
       let wins = winRef as? [AXUIElement] {
        for w in wins {
            if axBool(w, kAXMinimizedAttribute) {
                didUnminimize = true
                AXUIElementSetAttributeValue(w, kAXMinimizedAttribute as CFString, kCFBooleanFalse)
            }
        }
    }

    // 2. Reopen main window via /usr/bin/open -a (handles red-X closed windows with wins=0)
    app.unhide()
    let appPath = app.bundleURL?.path ?? "/Applications/企业微信.app"
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/bin/open")
    proc.arguments = ["-a", appPath]
    try? proc.run()
    proc.waitUntilExit()
    raiseWeComWindows(app)
    _ = app.activate()

    // 3. Poll every 30ms (up to 1.8s) for AXWindow to become visible (not minimized/hidden)
    for _ in 0..<60 {
        let (snap, _) = captureSnapshot()
        if snap.ok && !snap.minimized && !snap.hidden {
            if didUnminimize {
                // Account for time already elapsed during /usr/bin/open -a so we don't double-wait
                let elapsedMs = Int((DispatchTime.now().uptimeNanoseconds - wakeStartNs) / 1_000_000)
                let remainMs = max(0, 380 - elapsedMs)
                if remainMs > 0 {
                    usleep(useconds_t(remainMs * 1000))
                }
                raiseWeComWindows(app)
                _ = app.activate()
            }
            let (freshSnap, _) = didUnminimize ? captureSnapshot() : (snap, nil)
            return ActionResultJSON(
                ok: true,
                action: "wake",
                detail: "WeCom window awakened (activeChat=\(freshSnap.activeChat?.title ?? ""), unminimized=\(didUnminimize))",
                previousAppBundleId: prevBundleId,
                error: nil
            )
        }
        usleep(30_000)
    }

    return ActionResultJSON(
        ok: false,
        action: "wake",
        detail: "",
        previousAppBundleId: prevBundleId,
        error: "Timed out waiting for WeCom AXWindow after wake."
    )
}

func hideWeCom(style: String, restoreAppBundleId: String?) -> ActionResultJSON {
    guard let app = findWeComApp() else {
        return ActionResultJSON(
            ok: false,
            action: "hide",
            detail: "",
            previousAppBundleId: restoreAppBundleId,
            error: "WeCom is not running."
        )
    }

    if style == "minimize" {
        let axApp = AXUIElementCreateApplication(app.processIdentifier)
        var winRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &winRef) == .success,
           let wins = winRef as? [AXUIElement] {
            for w in wins {
                AXUIElementSetAttributeValue(w, kAXMinimizedAttribute as CFString, kCFBooleanTrue)
            }
        }
    } else {
        _ = app.hide()
    }
    usleep(80_000)

    if let bid = restoreAppBundleId, !bid.isEmpty, bid != app.bundleIdentifier {
        if let prevApp = NSRunningApplication.runningApplications(withBundleIdentifier: bid).first {
            _ = prevApp.activate()
        }
    }

    return ActionResultJSON(
        ok: true,
        action: "hide",
        detail: "WeCom \(style == "minimize" ? "minimized" : "hidden") back to background" + (restoreAppBundleId != nil ? " (restored \(restoreAppBundleId!))" : ""),
        previousAppBundleId: restoreAppBundleId,
        error: nil
    )
}

func rosterOverlapCount(visibleMembers: [String], requiredMembers: [String]) -> Int {
    guard !visibleMembers.isEmpty, !requiredMembers.isEmpty else { return 0 }
    let visibleSet = Set(visibleMembers.map { $0.trimmingCharacters(in: .whitespacesAndNewlines) })
    var hits = 0
    for req in requiredMembers {
        let clean = req.trimmingCharacters(in: .whitespacesAndNewlines)
        if !clean.isEmpty && visibleSet.contains(clean) {
            hits += 1
        }
    }
    return hits
}

func verifyTargetChat(
    _ snap: SnapshotJSON,
    target: String,
    minMembers: Int,
    requiredMembers: [String]
) -> (ok: Bool, detail: String) {
    guard snap.ok, let chat = snap.activeChat else {
        return (false, snap.error ?? "Snapshot unavailable")
    }
    let actualTitle = chat.title
    let actualMembers = chat.memberCount ?? 0

    // 1) Physical member count lock (never bypassed)
    if minMembers > 0 && actualMembers < minMembers {
        return (false, "Safety abort: activeChat memberCount=\(actualMembers) < required minMembers=\(minMembers).")
    }

    // 2) Roster fingerprint check (Route A: width-independent physical identity via right-sidebar roster)
    let neededOverlap = min(4, requiredMembers.count)
    let overlap = rosterOverlapCount(visibleMembers: chat.groupMembers, requiredMembers: requiredMembers)
    let rosterVerified = (!requiredMembers.isEmpty && overlap >= neededOverlap)
    if !requiredMembers.isEmpty && !rosterVerified {
        return (false, "Safety abort: roster overlap \(overlap)/\(requiredMembers.count) < required \(neededOverlap) (title='\(actualTitle)', members=\(actualMembers)).")
    }

    // 3) Title consistency check:
    //    - Exact title match -> PASS
    //    - Non-empty DIFFERENT title -> ALWAYS HARD ABORT!
    //    - Empty title '' (e.g. during signup flood or same-width pinned group) -> PASS ONLY when
    //      BOTH memberCount >= minMembers AND roster fingerprint are physically verified!
    if actualTitle == target {
        return (true, "exact_title+physical(members=\(actualMembers), overlap=\(overlap))")
    }
    if !actualTitle.isEmpty {
        return (false, "Safety abort: activeChat '\(actualTitle)' does not exactly match required target '\(target)'.")
    }
    if minMembers > 0 && actualMembers >= minMembers && rosterVerified {
        return (true, "roster_fingerprint_verified(members=\(actualMembers), overlap=\(overlap)/\(requiredMembers.count))")
    }
    return (false, "Safety abort: activeChat '' does not exactly match required target '\(target)' (members=\(actualMembers), overlap=\(overlap)).")
}

func switchSession(targetName: String) -> ActionResultJSON {
    let (snap, _) = captureSnapshot()
    guard snap.ok else {
        return ActionResultJSON(ok: false, action: "switch", detail: "", previousAppBundleId: nil, error: snap.error)
    }
    // Strict EXACT session name match only (never substring-match similar group names!)
    guard let session = snap.sessions.first(where: { $0.name == targetName }) else {
        return ActionResultJSON(
            ok: false,
            action: "switch",
            detail: "",
            previousAppBundleId: nil,
            error: "Session '\(targetName)' not visible (exact match) in left conversation list."
        )
    }

    guard activateWeCom() else {
        return ActionResultJSON(
            ok: false,
            action: "switch",
            detail: "",
            previousAppBundleId: nil,
            error: "Failed to bring WeCom window to front before clicking '\(targetName)'."
        )
    }
    // Re-read coordinates right after activation in case window moved across displays/Spaces
    let freshClick = captureSnapshot().0.sessions.first(where: { $0.name == targetName })?.clickPoint ?? session.clickPoint
    postMouseClick(at: CGPoint(x: freshClick.x, y: freshClick.y))
    usleep(100_000)
    return ActionResultJSON(
        ok: true,
        action: "switch",
        detail: "Clicked exact session '\(session.name)' at (\(Int(freshClick.x)), \(Int(freshClick.y)))",
        previousAppBundleId: nil,
        error: nil
    )
}

func sendOrDraftMessage(
    text: String,
    mode: String,
    sessionName: String?,
    minMembers: Int = 0,
    requiredMembers: [String] = []
) -> ActionResultJSON {
    let prevBundleId = NSWorkspace.shared.frontmostApplication?.bundleIdentifier
    var snap: SnapshotJSON
    var verifyNote = "unscoped"

    if let target = sessionName, !target.isEmpty {
        let (preSnap, _) = captureSnapshot()
        let preCheck = verifyTargetChat(preSnap, target: target, minMembers: minMembers, requiredMembers: requiredMembers)
        if preCheck.ok {
            snap = preSnap
            verifyNote = preCheck.detail
        } else {
            let sw = switchSession(targetName: target)
            if !sw.ok {
                return sw
            }
            usleep(120_000)
            snap = captureSnapshot().0
            var retries = 0
            while retries < 2 && snap.ok {
                let chk = verifyTargetChat(snap, target: target, minMembers: minMembers, requiredMembers: requiredMembers)
                if chk.ok {
                    verifyNote = chk.detail
                    break
                }
                // Only settle-retry when title is empty ''; never retry on a different non-empty chat name
                if !(snap.activeChat?.title ?? "").isEmpty {
                    break
                }
                usleep(100_000)
                snap = captureSnapshot().0
                retries += 1
            }
        }
    } else {
        snap = captureSnapshot().0
    }

    guard snap.ok, let anchors = snap.anchors, let inputPt = anchors.inputClickPoint else {
        return ActionResultJSON(
            ok: false,
            action: "send",
            detail: "",
            previousAppBundleId: prevBundleId,
            error: snap.error ?? "Input anchor not found on WeCom window."
        )
    }

    // Hard physical verification right before pasting/sending:
    if let target = sessionName, !target.isEmpty {
        let finalCheck = verifyTargetChat(snap, target: target, minMembers: minMembers, requiredMembers: requiredMembers)
        if !finalCheck.ok {
            return ActionResultJSON(
                ok: false,
                action: "send",
                detail: "",
                previousAppBundleId: prevBundleId,
                error: finalCheck.detail
            )
        }
        verifyNote = finalCheck.detail
    } else if minMembers > 0 {
        let actualMembers = snap.activeChat?.memberCount ?? 0
        if actualMembers < minMembers {
            return ActionResultJSON(
                ok: false,
                action: "send",
                detail: "",
                previousAppBundleId: prevBundleId,
                error: "Safety abort: activeChat memberCount=\(actualMembers) < required minMembers=\(minMembers)."
            )
        }
    }

    let pb = NSPasteboard.general
    let previousString = pb.string(forType: .string)
    pb.clearContents()
    pb.setString(text, forType: .string)

    guard activateWeCom() else {
        if let prev = previousString {
            pb.clearContents()
            pb.setString(prev, forType: .string)
        }
        return ActionResultJSON(
            ok: false,
            action: "send",
            detail: "",
            previousAppBundleId: prevBundleId,
            error: "Failed to bring WeCom window to front before typing."
        )
    }
    postMouseClick(at: CGPoint(x: inputPt.x, y: inputPt.y))
    usleep(60_000)
    postCommandA()
    usleep(25_000)
    postCommandV()
    usleep(110_000)

    var sentDetail = "Drafted into input box (mode=draft, \(verifyNote))"
    if mode.lowercased() == "auto" {
        // Note: WeCom DirectUI ignores kAXPressAction on '发送(S)' (returns success as a no-op).
        // Always perform a real CGEvent mouse click on the '发送(S)' button anchor!
        if let sendPt = anchors.sendButton {
            postMouseClick(at: CGPoint(x: sendPt.x, y: sendPt.y))
            sentDetail = "Sent message via real click on '发送(S)' button at (\(Int(sendPt.x)), \(Int(sendPt.y))) (mode=auto, \(verifyNote))"
            usleep(70_000)
        } else {
            return ActionResultJSON(
                ok: false,
                action: "send",
                detail: "Text pasted into input box, but '发送(S)' button anchor was not found.",
                previousAppBundleId: prevBundleId,
                error: "Send button anchor missing."
            )
        }
    }

    if let prev = previousString {
        pb.clearContents()
        pb.setString(prev, forType: .string)
    }

    return ActionResultJSON(ok: true, action: "send", detail: sentDetail, previousAppBundleId: prevBundleId, error: nil)
}

// MARK: - CLI Entrypoint & Persistent Daemon Mode

func printJSON<T: Encodable>(_ value: T) {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    if let data = try? encoder.encode(value), let str = String(data: data, encoding: .utf8) {
        print(str)
    }
}

func writeLineJSON<T: Encodable>(_ value: T) {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    if var data = try? encoder.encode(value) {
        data.append(0x0A)
        FileHandle.standardOutput.write(data)
    }
}

struct DaemonRequest: Decodable {
    let cmd: String
    let style: String?
    let restore_app: String?
    let session: String?
    let text: String?
    let mode: String?
    let min_members: Int?
    let required_members: [String]?
}

func runDaemonLoop() {
    // Persistent JSONL stdin->stdout worker: keeps a single SkyLight/AX/TCC session
    // instead of spawning hundreds of thousands of short-lived processes per day.
    // Pre-warm SkyLight / CGEvent / AppKit font once at startup so the first real click
    // never pays a ~500ms cold-start penalty.
    autoreleasepool {
        _ = CGEventSource(stateID: .hidSystemState)
        _ = NSWorkspace.shared.frontmostApplication
        _ = measureHeaderTitleWidth("国家舆情报告工作总群")
    }
    let decoder = JSONDecoder()
    while let line = readLine(strippingNewline: true) {
        let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { continue }

        var shouldExit = false
        autoreleasepool {
            // Pump RunLoop briefly so NSWorkspace.shared.runningApplications stays fresh
            RunLoop.current.run(mode: .default, before: Date(timeIntervalSinceNow: 0.001))

            guard let data = trimmed.data(using: .utf8),
                  let req = try? decoder.decode(DaemonRequest.self, from: data) else {
                writeLineJSON(ActionResultJSON(ok: false, action: "daemon", detail: "", previousAppBundleId: nil, error: "Invalid JSON request"))
                return
            }

            switch req.cmd {
            case "ping":
                writeLineJSON(ActionResultJSON(ok: true, action: "ping", detail: "pong", previousAppBundleId: nil, error: nil))
            case "quit":
                writeLineJSON(ActionResultJSON(ok: true, action: "quit", detail: "bye", previousAppBundleId: nil, error: nil))
                shouldExit = true
            case "snapshot":
                let (snap, _) = captureSnapshot()
                writeLineJSON(snap)
            case "notifications":
                let notif = captureNotifications()
                writeLineJSON(notif)
            case "wake":
                writeLineJSON(wakeWeCom())
            case "hide":
                writeLineJSON(hideWeCom(style: req.style ?? "hide", restoreAppBundleId: req.restore_app))
            case "switch":
                let target = req.session ?? ""
                if target.isEmpty {
                    writeLineJSON(ActionResultJSON(ok: false, action: "switch", detail: "", previousAppBundleId: nil, error: "Missing session"))
                } else {
                    writeLineJSON(switchSession(targetName: target))
                }
            case "send":
                let text = req.text ?? ""
                if text.isEmpty {
                    writeLineJSON(ActionResultJSON(ok: false, action: "send", detail: "", previousAppBundleId: nil, error: "Missing text"))
                } else {
                    writeLineJSON(sendOrDraftMessage(
                        text: text,
                        mode: req.mode ?? "draft",
                        sessionName: req.session,
                        minMembers: req.min_members ?? 0,
                        requiredMembers: req.required_members ?? []
                    ))
                }
            default:
                writeLineJSON(ActionResultJSON(ok: false, action: req.cmd, detail: "", previousAppBundleId: nil, error: "Unknown command '\(req.cmd)'"))
            }
        }
        if shouldExit {
            break
        }
    }
}

let args = Array(CommandLine.arguments.dropFirst())
let cmd = args.first ?? "snapshot"

switch cmd {
case "daemon":
    runDaemonLoop()

case "snapshot":
    let (snap, _) = captureSnapshot()
    printJSON(snap)

case "notifications":
    let notif = captureNotifications()
    printJSON(notif)

case "wake":
    let res = wakeWeCom()
    printJSON(res)
    if !res.ok { exit(1) }

case "hide":
    var restoreApp: String? = nil
    var style = "hide"
    var i = 1
    while i < args.count {
        if args[i] == "--restore-app" && i + 1 < args.count {
            restoreApp = args[i + 1]
            i += 2
        } else if args[i] == "--style" && i + 1 < args.count {
            style = args[i + 1]
            i += 2
        } else {
            i += 1
        }
    }
    let res = hideWeCom(style: style, restoreAppBundleId: restoreApp)
    printJSON(res)
    if !res.ok { exit(1) }

case "switch":
    var target = ""
    var i = 1
    while i < args.count {
        if args[i] == "--session" && i + 1 < args.count {
            target = args[i + 1]
            i += 2
        } else {
            i += 1
        }
    }
    if target.isEmpty {
        printJSON(ActionResultJSON(ok: false, action: "switch", detail: "", previousAppBundleId: nil, error: "Missing --session <name>"))
        exit(1)
    }
    let res = switchSession(targetName: target)
    printJSON(res)
    if !res.ok { exit(1) }

case "send":
    var text = ""
    var mode = "draft"
    var session: String? = nil
    var minMembers = 0
    var requiredMembers: [String] = []
    var i = 1
    while i < args.count {
        if args[i] == "--text" && i + 1 < args.count {
            text = args[i + 1]
            i += 2
        } else if args[i] == "--mode" && i + 1 < args.count {
            mode = args[i + 1]
            i += 2
        } else if args[i] == "--session" && i + 1 < args.count {
            session = args[i + 1]
            i += 2
        } else if args[i] == "--min-members" && i + 1 < args.count {
            minMembers = Int(args[i + 1]) ?? 0
            i += 2
        } else if args[i] == "--required-members" && i + 1 < args.count {
            requiredMembers = args[i + 1].split(separator: ",").map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
            i += 2
        } else {
            i += 1
        }
    }
    if text.isEmpty {
        printJSON(ActionResultJSON(ok: false, action: "send", detail: "", previousAppBundleId: nil, error: "Missing --text <content>"))
        exit(1)
    }
    let res = sendOrDraftMessage(text: text, mode: mode, sessionName: session, minMembers: minMembers, requiredMembers: requiredMembers)
    printJSON(res)
    if !res.ok { exit(1) }

default:
    printJSON(ActionResultJSON(
        ok: false,
        action: cmd,
        detail: "Usage: wecom-bridge [snapshot | notifications | wake | hide [--restore-app <bid>] | switch --session <name> | send --text <text> --mode <draft|auto> [--session <name>]]",
        previousAppBundleId: nil,
        error: "Unknown command '\(cmd)'"
    ))
    exit(1)
}
