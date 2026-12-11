// The demo app: three screens, and the few lines an app needs to be driven by ios-runtime-wrks.
//
// When IRW_SESSION is set the app walks through its own screens. For each one it writes
// Library/IRW/ready-NNN.json, waits for Library/IRW/ack-NNN, and finally writes done.json.
// Without the variable it is an ordinary app.
import SwiftUI

@main
struct DemoApp: App {
    var body: some Scene {
        WindowGroup { Root() }
    }
}

struct Screen: Identifiable {
    let id: String
    let title: String
    let color: Color
}

let screens = [
    Screen(id: "welcome", title: "Welcome", color: .indigo),
    Screen(id: "list", title: "A list", color: .teal),
    Screen(id: "detail", title: "A detail", color: .orange),
]

struct Root: View {
    @State private var current = 0

    var body: some View {
        let screen = screens[current]
        VStack(spacing: 16) {
            Text(screen.title).font(.largeTitle.bold())
            Text("Screen \(current + 1) of \(screens.count)").foregroundStyle(.secondary)
            if screen.id == "list" {
                ForEach(1...5, id: \.self) { n in
                    Text("Row \(n)").frame(maxWidth: .infinity, alignment: .leading).padding().background(.thinMaterial, in: .rect(cornerRadius: 12))
                }
            }
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(screen.color.gradient)
        .task {
            guard let session = ProcessInfo.processInfo.environment["IRW_SESSION"] else { return }
            await Autopilot(session: session).run { current = $0 }
        }
    }
}

/// The app side of the protocol (docs/protocol.md), in full.
struct Autopilot {
    let session: String
    let directory = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0].appendingPathComponent("IRW")

    @MainActor
    func run(show: (Int) -> Void) async {
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        for (n, screen) in screens.enumerated() {
            show(n)
            try? await Task.sleep(for: .milliseconds(600))          // let the screen settle
            let size = UIScreen.main.bounds.size
            let info: [String: Any] = ["id": screen.id, "title": screen.title, "session": session,
                                       "width": size.width, "height": size.height]
            write(info, to: String(format: "ready-%03d.json", n))
            let ack = directory.appendingPathComponent(String(format: "ack-%03d", n))
            while !FileManager.default.fileExists(atPath: ack.path) {
                try? await Task.sleep(for: .milliseconds(40))
            }
        }
        write(["steps": screens.count], to: "done.json")
    }

    func write(_ object: [String: Any], to name: String) {
        guard let data = try? JSONSerialization.data(withJSONObject: object) else { return }
        try? data.write(to: directory.appendingPathComponent(name), options: .atomic)
    }
}
