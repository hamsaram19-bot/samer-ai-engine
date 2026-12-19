# SAMER AI for iOS

This is a native SwiftUI shell around the production SAMER dashboard.

## Build
Open `SAMERApp.xcodeproj` in Xcode 15 or newer, select an iPhone simulator, then Build. The project targets iOS 16.4+.

## Physical iPhone / App Store
Select a unique bundle identifier and choose an Apple Developer signing team in Xcode. A paid Apple Developer Program membership is required for App Store distribution and TestFlight distribution. This repository does not contain signing certificates or provisioning profiles.

## Notifications
The hosted dashboard supports standards-based Web Push. On iOS 16.4+, install the dashboard from Safari using Share → Add to Home Screen, then enable notifications inside the installed web app. The native wrapper currently does not request APNs entitlements or implement native APNs delivery. No Apple signing keys or credentials are stored here.

The app only displays the hosted paper-trading dashboard. It does not submit exchange orders or handle withdrawals.
