package com.example.patrolscope

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.bluetooth.BluetoothManager
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanResult as BleResult
import android.bluetooth.le.ScanSettings
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.media.AudioManager
import android.media.ToneGenerator
import android.net.wifi.WifiManager
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.VibrationEffect
import android.os.Vibrator
import androidx.core.app.NotificationCompat
import java.util.concurrent.ConcurrentHashMap

/**
 * Foreground service that passively listens for BLE advertisements and Wi-Fi
 * beacons, matches them against signatures.json, and tracks proximity.
 *
 * Passive only: it never connects to, pairs with, or transmits to any device.
 */
@SuppressLint("MissingPermission") // permissions are requested in MainActivity before start
class ScannerService : Service() {

    private class Track(
        val id: String,
        val source: Source,
        var name: String?,
        var labels: List<String>,
        var score: Int,
        val firstSeen: Long,
    ) {
        val prox = ProximityEstimator()
        var lastSeen: Long = firstSeen
    }

    private val tracks = ConcurrentHashMap<String, Track>()
    private val seenAny = HashSet<String>()
    private val main = Handler(Looper.getMainLooper())
    private lateinit var db: SignatureDb
    private lateinit var nm: NotificationManager
    private var lastAlertAt = 0L
    private var lastAlertBand: Band = Band.FAR

    // ---------------- BLE ----------------
    private val bleCallback = object : ScanCallback() {
        override fun onScanResult(callbackType: Int, r: BleResult) = handleBle(r)
        override fun onBatchScanResults(results: MutableList<BleResult>) = results.forEach(::handleBle)
        override fun onScanFailed(errorCode: Int) {
            Repo.status.value = "BLE scan failed ($errorCode)"
        }
    }

    private fun handleBle(r: BleResult) {
        val mac = r.device.address ?: return
        val rec = r.scanRecord
        val mfr = HashSet<Int>()
        rec?.manufacturerSpecificData?.let { for (i in 0 until it.size()) mfr += it.keyAt(i) }
        val uuid16 = HashSet<Int>()
        rec?.serviceUuids?.forEach { u ->
            // Bluetooth base UUID: 0000xxxx-0000-1000-8000-00805f9b34fb
            val s = u.uuid.toString()
            if (s.endsWith("-0000-1000-8000-00805f9b34fb") && s.startsWith("0000"))
                uuid16 += s.substring(4, 8).toInt(16)
        }
        rec?.serviceData?.keys?.forEach { u ->
            val s = u.uuid.toString()
            if (s.endsWith("-0000-1000-8000-00805f9b34fb") && s.startsWith("0000"))
                uuid16 += s.substring(4, 8).toInt(16)
        }
        val name = rec?.deviceName
        val hits = db.matchBle(mac, name, mfr, uuid16)
        observe(mac, Source.BLE, name, hits, r.rssi)
    }

    // ---------------- Wi-Fi ----------------
    private val wifiReceiver = object : BroadcastReceiver() {
        override fun onReceive(c: Context, i: Intent) = readWifi()
    }

    private fun readWifi() {
        val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
        @Suppress("DEPRECATION")
        wm.scanResults.forEach { r ->
            val bssid = r.BSSID ?: return@forEach
            @Suppress("DEPRECATION")
            val ssid = r.SSID
            val hits = db.matchWifi(bssid, ssid)
            observe(bssid, Source.WIFI, ssid, hits, r.level)
        }
    }

    // Android allows ~4 foreground scans / 2 min. We ask every 35 s and ALSO
    // read results whenever any app's scan completes (the receiver above).
    private val wifiKick = object : Runnable {
        override fun run() {
            val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
            @Suppress("DEPRECATION")
            wm.startScan()
            main.postDelayed(this, 35_000)
        }
    }

    // ---------------- Core ----------------
    private fun observe(id: String, src: Source, name: String?, hits: List<Hit>, rssi: Int) {
        if (seenAny.add(id)) Repo.totalSeen.value = seenAny.size
        if (hits.isEmpty()) return
        val now = System.currentTimeMillis()
        val t = tracks.getOrPut(id) {
            Track(id, src, name, hits.map { it.label }, SignatureDb.score(hits), now)
        }
        if (name != null) t.name = name
        t.labels = hits.map { it.label }.distinct()
        t.score = SignatureDb.score(hits)
        t.lastSeen = now
        t.prox.update(rssi)
        publish()
    }

    private fun publish() {
        val now = System.currentTimeMillis()
        tracks.values.removeIf { now - it.lastSeen > 60_000 } // drop after 60 s silence
        val list = tracks.values.map { t ->
            val tx = if (t.source == Source.WIFI) -40 else -59
            Contact(
                id = t.id, source = t.source, name = t.name, labels = t.labels,
                score = t.score, rssi = t.prox.smoothedRssi ?: 0,
                band = t.prox.band(tx), distanceM = (t.prox.distanceMeters(tx) ?: 0.0).toInt(),
                firstSeen = t.firstSeen, lastSeen = t.lastSeen,
            )
        }.sortedWith(compareByDescending<Contact> { it.score >= Prefs.threshold.value }.thenBy { it.distanceM })
        Repo.contacts.value = list
        maybeAlert(list)
    }

    private fun maybeAlert(list: List<Contact>) {
        val top = list.firstOrNull { it.score >= Prefs.threshold.value && it.band != Band.FAR } ?: return
        val now = System.currentTimeMillis()
        val closer = top.band.ordinal < lastAlertBand.ordinal
        if (now - lastAlertAt < 20_000 && !closer) return
        lastAlertAt = now
        lastAlertBand = top.band

        val n = NotificationCompat.Builder(this, CH_ALERT)
            .setSmallIcon(android.R.drawable.ic_dialog_alert)
            .setContentTitle("Possible patrol vehicle - ${top.band.label.substringBefore("  ")}")
            .setContentText("${top.labels.first()}  (${top.score}% match)")
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_ALARM)
            .setAutoCancel(true)
            .setContentIntent(openApp())
            .build()
        nm.notify(2, n)

        if (Prefs.sound.value) runCatching {
            ToneGenerator(AudioManager.STREAM_NOTIFICATION, 80)
                .startTone(ToneGenerator.TONE_PROP_BEEP2, 400)
        }
        if (Prefs.vibrate.value) {
            @Suppress("DEPRECATION")
            (getSystemService(VIBRATOR_SERVICE) as Vibrator).vibrate(
                VibrationEffect.createWaveform(longArrayOf(0, 200, 120, 200), -1)
            )
        }
    }

    // ---------------- Lifecycle ----------------
    override fun onCreate() {
        super.onCreate()
        Prefs.init(this)
        db = SignatureDb(this)
        nm = getSystemService(NOTIFICATION_SERVICE) as NotificationManager
        nm.createNotificationChannel(NotificationChannel(CH_RUN, "Scanning", NotificationManager.IMPORTANCE_LOW))
        nm.createNotificationChannel(NotificationChannel(CH_ALERT, "Alerts", NotificationManager.IMPORTANCE_HIGH))
    }

    private fun openApp() = PendingIntent.getActivity(
        this, 0, Intent(this, MainActivity::class.java),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
    )

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopSelf()
            return START_NOT_STICKY
        }
        val n: Notification = NotificationCompat.Builder(this, CH_RUN)
            .setSmallIcon(android.R.drawable.ic_menu_compass)
            .setContentTitle("PatrolScope scanning")
            .setContentText("Passive BLE + Wi-Fi observation")
            .setOngoing(true)
            .setContentIntent(openApp())
            .build()
        startForeground(1, n)

        val bt = (getSystemService(BLUETOOTH_SERVICE) as BluetoothManager).adapter
        val scanner = bt?.bluetoothLeScanner
        if (scanner == null) {
            Repo.status.value = "Bluetooth is off"
        } else {
            val settings = ScanSettings.Builder()
                .setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
                .setReportDelay(0)
                .build()
            scanner.startScan(null, settings, bleCallback)
            Repo.status.value = "Scanning"
        }
        registerReceiver(wifiReceiver, IntentFilter(WifiManager.SCAN_RESULTS_AVAILABLE_ACTION))
        main.post(wifiKick)
        Repo.running.value = true
        return START_STICKY
    }

    override fun onDestroy() {
        main.removeCallbacksAndMessages(null)
        runCatching {
            (getSystemService(BLUETOOTH_SERVICE) as BluetoothManager).adapter
                ?.bluetoothLeScanner?.stopScan(bleCallback)
        }
        runCatching { unregisterReceiver(wifiReceiver) }
        tracks.clear()
        Repo.contacts.value = emptyList()
        Repo.running.value = false
        Repo.status.value = "Stopped"
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {
        const val ACTION_STOP = "com.example.patrolscope.STOP"
        private const val CH_RUN = "run"
        private const val CH_ALERT = "alert"
    }
}
