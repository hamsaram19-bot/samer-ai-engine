import SwiftUI
import UIKit
import WebKit

private let dashboardURL = URL(string: "https://samer-ai-engine-production.up.railway.app/")!

struct ContentView: View {
    @State private var reloadToken = UUID()

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("SAMER AI")
                        .font(.headline.weight(.bold))
                    Text("OODA PRO · Paper Trading")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button {
                    reloadToken = UUID()
                } label: {
                    Image(systemName: "arrow.clockwise")
                        .font(.headline)
                        .padding(10)
                }
                .accessibilityLabel("Reload dashboard")
            }
            .padding(.horizontal, 16)
            .padding(.top, 8)
            .padding(.bottom, 8)

            DashboardWebView(url: dashboardURL)
                .id(reloadToken)
                .background(Color(red: 0.035, green: 0.055, blue: 0.10))
        }
        .background(Color(red: 0.035, green: 0.055, blue: 0.10))
    }
}

private struct DashboardWebView: UIViewRepresentable {
    let url: URL

    func makeUIView(context: Context) -> WKWebView {
        let configuration = WKWebViewConfiguration()
        configuration.defaultWebpagePreferences.allowsContentJavaScript = true
        let view = WKWebView(frame: .zero, configuration: configuration)
        view.isOpaque = false
        view.backgroundColor = UIColor(red: 0.035, green: 0.055, blue: 0.10, alpha: 1)
        view.scrollView.contentInsetAdjustmentBehavior = .never
        view.allowsBackForwardNavigationGestures = true
        view.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 30))
        return view
    }

    func updateUIView(_ uiView: WKWebView, context: Context) {}
}
