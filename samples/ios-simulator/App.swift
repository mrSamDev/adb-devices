import SwiftUI

@main
struct SampleApp: App {
    @State private var signedIn = false
    var body: some Scene {
        WindowGroup {
            Group {
                if signedIn { ProfileView(signedIn: $signedIn) } else { LoginView(signedIn: $signedIn) }
            }
            .onOpenURL { signedIn = $0.path == "/profile" }
        }
    }
}

struct LoginView: View {
    @Binding var signedIn: Bool
    @State private var username = ""
    var body: some View {
        VStack(spacing: 24) {
            Text("Sign in").font(.title).accessibilityIdentifier("login_title")
            TextField("Username", text: $username)
                .textFieldStyle(.roundedBorder)
                .autocorrectionDisabled()
                .textInputAutocapitalization(.never)
                .accessibilityIdentifier("username_input")
            Button("Log in") {
                NSLog("SampleApp login tapped")
                signedIn = true
            }
            .accessibilityIdentifier("login_button")
        }
        .padding()
    }
}

struct ProfileView: View {
    @Binding var signedIn: Bool
    var body: some View {
        VStack(spacing: 24) {
            Text("Profile").font(.title).accessibilityIdentifier("profile_title")
            Button("Log out") { signedIn = false }.accessibilityIdentifier("logout_button")
        }
    }
}
