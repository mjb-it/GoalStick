# GoalStick Android App

Android companion app for the GoalStick NHL goal celebration light system.

## Features

- Finds the GoalStick over Bluetooth (classic RFCOMM / SPP)
- Remembers every GoalStick it has connected to and reconnects by itself
- Sets up a new stick's WiFi and changes it later
- Sets the team and the TV delay at any time
- **Puck dropped**: tap it when a period starts on your TV and the stick
  works out how far the TV is behind the game (the stick knows when the
  period really started)
- Fires a test celebration
- Shows the Pi's IP address once it is online

## How It Talks to the Pi

Messages are JSON objects, one per line, in both directions. Requests are
serialized so a config fetch and a button tap never interleave. Each request
waits up to 15 seconds for a reply; on timeout the socket is closed and the
UI shows an error.

The stick is always discoverable and connectable. The app scans by itself
the first time, asks before connecting to a stick it has not used, and from
then on connects to a remembered stick whenever it is on screen. A stick
with no WiFi shows only the WiFi setup screen; otherwise WiFi is changed
from the Change WiFi dialog. Neither needs the stick's button, which is for
factory reset only.

The app connects with an insecure RFCOMM socket by SPP UUID and falls back to
channel 1 if the Pi's SDP record is missing. It never pairs with the stick.

## Requirements

- Android Studio Hedgehog (2023.1.1) or newer
- Android SDK 34
- Kotlin 1.9+

## Project Structure

```
Android/
├── app/
│   ├── src/main/
│   │   ├── java/com/goalstick/android/  # Kotlin source
│   │   ├── res/                          # Resources
│   │   └── AndroidManifest.xml
│   └── build.gradle
├── build.gradle
├── settings.gradle
└── README.md
```

## Building

1. Open the `Android` directory in Android Studio
2. Sync Gradle files
3. Build → Make Project (Ctrl+F9)

## Running

1. Connect an Android device or start an emulator
2. Run → Run 'app' (Shift+F10)

## Architecture

- **Language**: Kotlin
- **UI**: XML layouts with Material3 components
- **Min SDK**: 24 (Android 7.0)
- **Target SDK**: 34 (Android 14)
