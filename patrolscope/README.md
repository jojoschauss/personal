# PatrolScope

Passive Android app that listens for Bluetooth LE advertisements and Wi-Fi beacons, matches them against a
signature list for law-enforcement vehicle gear, and shows a smoothed proximity band with alerts.

It never connects to, pairs with, or transmits to anything. Android 8+ (minSdk 26), no root.

## Build
No local Android Studio? Push this folder to a GitHub repo: `.github/workflows/build.yml` compiles a debug APK
(Actions tab > Build APK > artifacts). Or locally: `./gradlew assembleDebug`.

1. Open this folder in Android Studio (Koala or newer) and let Gradle sync.
2. Run on a physical phone (emulators have no BLE radio).
3. Tap START, grant Location (needed by Android for Wi-Fi/BLE scan results), Nearby devices and Notifications.
4. Settings > Battery > PatrolScope > Unrestricted, otherwise Samsung/Xiaomi/OnePlus will kill the scan.

## How detection works
| Signal | Why it matters | Weight |
|---|---|---|
| BLE OUI `00:25:DF` | Axon body cams, Signal devices, fleet gear | 75 |
| BLE manufacturer ID `0x034D` | TASER / Axon company ID in the advertisement | 70 |
| BLE service UUIDs `0xFC81 / 0xFE6B / 0xFE6C` | Reported Axon services | 60 |
| Wi-Fi OUI Cradlepoint / Peplink | In-vehicle routers (also used by buses, utilities) | 15-25 |

Multiple hits are combined into a 0-100 match score. Alert fires at 50+.
All identifiers live in `app/src/main/assets/signatures.json`. Edit and extend it for your region.

## Proximity
`Proximity.kt` smooths RSSI with an EMA and converts via a log-distance model into four bands:
Immediate (<15 m), Near (15-50 m), In area (50-150 m), Far. Treat it as a hint, not a measurement.

## Limits you should know
- BLE advertising RSSI is noisy; a phone hears one of three advertising channels at a time.
- Wi-Fi: Android allows about 4 scans per 2 min per foreground app (1 per 30 min in background).
  The app requests a scan every 35 s and also reads results whenever any app's scan completes.
- Plenty of departments or vehicles will not broadcast anything you can match. A clear screen is not a guarantee.
- Some signature OUIs belong to hardware also used by non-police fleets, hence the low weights.
- Randomised MAC addresses on newer gear can bypass OUI matching; manufacturer ID and UUID matching help.

## Legal
Passively receiving publicly broadcast BLE/Wi-Fi is generally lawful, but laws on using detection devices
while driving, and on phone handling, vary by jurisdiction. Check yours (e.g. Saskatchewan / Canada rules)
before using it in a vehicle, and never handle the phone while driving.
