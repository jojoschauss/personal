package com.example.patrolscope

import android.Manifest
import android.bluetooth.BluetoothManager
import android.content.Intent
import android.content.pm.PackageManager
import android.location.LocationManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.core.*
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import androidx.core.location.LocationManagerCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.ln
import kotlin.math.min
import kotlin.math.sin

private val Bg = Color(0xFF05070A)
private val Panel = Color(0xFF0E141B)
private val PanelHi = Color(0xFF16202B)
private val Accent = Color(0xFF3DDC97)
private val Warn = Color(0xFFFFB020)
private val Hot = Color(0xFFFF4D4D)
private val Dim = Color(0xFF8A97A6)
private val Mono = FontFamily.Monospace

class MainActivity : ComponentActivity() {

    // Re-read on every resume so banners react to Bluetooth/Location being toggled.
    private var btOn by mutableStateOf(true)
    private var locOn by mutableStateOf(true)
    private var battOk by mutableStateOf(true)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        Prefs.init(this)
        setContent {
            MaterialTheme(colorScheme = darkColorScheme(background = Bg, surface = Panel, primary = Accent)) {
                Surface(Modifier.fillMaxSize(), color = Bg) { Screen() }
            }
        }
    }

    override fun onResume() {
        super.onResume()
        btOn = (getSystemService(BLUETOOTH_SERVICE) as BluetoothManager).adapter?.isEnabled == true
        locOn = LocationManagerCompat.isLocationEnabled(getSystemService(LOCATION_SERVICE) as LocationManager)
        battOk = (getSystemService(POWER_SERVICE) as PowerManager).isIgnoringBatteryOptimizations(packageName)
    }

    private fun neededPermissions(): Array<String> {
        val p = mutableListOf(Manifest.permission.ACCESS_FINE_LOCATION)
        if (Build.VERSION.SDK_INT >= 31) p += Manifest.permission.BLUETOOTH_SCAN
        if (Build.VERSION.SDK_INT >= 33) p += Manifest.permission.POST_NOTIFICATIONS
        return p.toTypedArray()
    }

    private fun hasCorePermissions(): Boolean = neededPermissions()
        .filter { it != Manifest.permission.POST_NOTIFICATIONS }
        .all { ContextCompat.checkSelfPermission(this, it) == PackageManager.PERMISSION_GRANTED }

    // ------------------------------------------------------------------ screen
    @Composable
    private fun Screen() {
        val running by Repo.running.collectAsState()
        val contacts by Repo.contacts.collectAsState()
        val seen by Repo.totalSeen.collectAsState()
        val status by Repo.status.collectAsState()
        var showSettings by remember { mutableStateOf(false) }
        var denied by remember { mutableStateOf(false) }

        // Resume hook so state banners refresh when returning from system settings.
        val owner = LocalLifecycleOwner.current
        DisposableEffect(owner) {
            val o = LifecycleEventObserver { _, e -> if (e == Lifecycle.Event.ON_RESUME) onResume() }
            owner.lifecycle.addObserver(o)
            onDispose { owner.lifecycle.removeObserver(o) }
        }

        // Keep the screen on while scanning (optional).
        LaunchedEffect(running, Prefs.keepAwake.value) {
            if (running && Prefs.keepAwake.value) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }

        fun start() = ContextCompat.startForegroundService(this, Intent(this, ScannerService::class.java))
        fun stop() = startService(Intent(this, ScannerService::class.java).setAction(ScannerService.ACTION_STOP))

        val launcher = rememberLauncherForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
            if (hasCorePermissions()) { denied = false; start() } else denied = true
        }

        val threshold = Prefs.threshold.value
        val alerting = contacts.filter { it.score >= threshold && it.band != Band.FAR }
        val nearest = alerting.minByOrNull { it.distanceM }

        Column(Modifier.fillMaxSize().padding(horizontal = 16.dp, vertical = 12.dp)) {
            Header(running) { showSettings = true }
            Spacer(Modifier.height(10.dp))

            // ---- actionable banners (only when something blocks scanning)
            if (denied) {
                Banner("Location and Nearby-devices access are required for Android to deliver scan results.",
                    "OPEN SETTINGS") {
                    startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:$packageName")))
                }
            }
            if (!btOn) Banner("Bluetooth is off. BLE detection is the strongest signal source.", "TURN ON") {
                startActivity(Intent(Settings.ACTION_BLUETOOTH_SETTINGS))
            }
            if (!locOn) Banner("Location services are off. Android hides Wi-Fi and BLE results without them.", "TURN ON") {
                startActivity(Intent(Settings.ACTION_LOCATION_SOURCE_SETTINGS))
            }
            if (running && !battOk) Banner("Battery optimisation may stop scanning when the screen locks.", "FIX") {
                startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")))
            }

            Radar(running, contacts, nearest)
            Spacer(Modifier.height(10.dp))
            StatusStrip(running, status, seen, alerting.size)
            Spacer(Modifier.height(8.dp))

            LazyColumn(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                if (contacts.isEmpty()) item { EmptyState(running) }
                items(contacts, key = { it.id }) { ContactRow(it, it.score >= threshold) }
            }

            Spacer(Modifier.height(8.dp))
            Button(
                onClick = { if (running) stop() else launcher.launch(neededPermissions()) },
                modifier = Modifier.fillMaxWidth().height(56.dp),
                shape = RoundedCornerShape(14.dp),
                colors = ButtonDefaults.buttonColors(
                    containerColor = if (running) PanelHi else Accent,
                    contentColor = if (running) Hot else Color.Black)
            ) { Text(if (running) "STOP SCANNING" else "START SCANNING", fontFamily = Mono,
                fontWeight = FontWeight.Bold, letterSpacing = 1.sp) }

            Text("Indicative only. Distance is estimated from signal strength and can be far off. " +
                "Not every patrol vehicle broadcasts. Never handle your phone while driving.",
                color = Dim, fontSize = 10.sp, modifier = Modifier.padding(top = 6.dp))
        }

        if (showSettings) SettingsDialog { showSettings = false; Prefs.save() }
    }

    // ------------------------------------------------------------------ pieces
    @Composable
    private fun Header(running: Boolean, onSettings: () -> Unit) {
        val pulse by rememberInfiniteTransition(label = "dot").animateFloat(
            0.35f, 1f, infiniteRepeatable(tween(900), RepeatMode.Reverse), label = "a")
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Box(Modifier.size(10.dp).clip(CircleShape)
                .background((if (running) Accent else Dim).copy(alpha = if (running) pulse else 0.6f)))
            Spacer(Modifier.width(10.dp))
            Column(Modifier.weight(1f)) {
                Text("PATROLSCOPE", color = Accent, fontFamily = Mono, fontWeight = FontWeight.Bold, fontSize = 20.sp)
                Text("passive BLE + Wi-Fi proximity", color = Dim, fontFamily = Mono, fontSize = 11.sp)
            }
            TextButton(onClick = onSettings) { Text("SETTINGS", color = Dim, fontFamily = Mono, fontSize = 12.sp) }
        }
    }

    @Composable
    private fun Banner(text: String, action: String, onClick: () -> Unit) {
        Row(
            Modifier.fillMaxWidth().padding(bottom = 8.dp).clip(RoundedCornerShape(10.dp))
                .background(Color(0xFF2A1F0A)).padding(start = 12.dp, top = 4.dp, bottom = 4.dp, end = 4.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text(text, color = Warn, fontSize = 12.sp, modifier = Modifier.weight(1f))
            TextButton(onClick = onClick) { Text(action, color = Warn, fontFamily = Mono,
                fontWeight = FontWeight.Bold, fontSize = 12.sp) }
        }
    }

    @Composable
    private fun StatusStrip(running: Boolean, status: String, seen: Int, matches: Int) {
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            Text(if (running) status.lowercase() else "idle", color = Dim, fontFamily = Mono, fontSize = 12.sp)
            Text("$seen radios heard", color = Dim, fontFamily = Mono, fontSize = 12.sp)
            Text("$matches matching", color = if (matches > 0) Warn else Dim, fontFamily = Mono,
                fontWeight = if (matches > 0) FontWeight.Bold else FontWeight.Normal, fontSize = 12.sp)
        }
    }

    @Composable
    private fun EmptyState(running: Boolean) {
        Column(Modifier.fillMaxWidth().padding(vertical = 28.dp), horizontalAlignment = Alignment.CenterHorizontally) {
            Text(if (running) "Listening" else "Ready", color = Color.White, fontFamily = Mono,
                fontWeight = FontWeight.Bold, fontSize = 16.sp)
            Spacer(Modifier.height(4.dp))
            Text(if (running) "Nothing matching a known signature in range."
                else "Start scanning to listen for known body-cam, in-car router and fleet signatures.",
                color = Dim, fontSize = 13.sp)
        }
    }

    @Composable
    private fun Radar(running: Boolean, contacts: List<Contact>, nearest: Contact?) {
        val color by animateColorAsState(
            when (nearest?.band) {
                Band.IMMEDIATE -> Hot
                Band.NEAR -> Warn
                Band.AREA -> Accent
                else -> if (running) Accent.copy(alpha = 0.55f) else Dim
            }, tween(400), label = "c")
        val sweep by rememberInfiniteTransition(label = "sweep").animateFloat(
            0f, 360f, infiniteRepeatable(tween(3200, easing = LinearEasing)), label = "s")
        val alertPulse by rememberInfiniteTransition(label = "pulse").animateFloat(
            0.15f, 0.5f, infiniteRepeatable(tween(if (nearest?.band == Band.IMMEDIATE) 450 else 900), RepeatMode.Reverse),
            label = "p")

        Column(Modifier.fillMaxWidth().clip(RoundedCornerShape(16.dp)).background(Panel).padding(16.dp)) {
            Text(
                when (nearest?.band) {
                    Band.IMMEDIATE -> "IMMEDIATE"
                    Band.NEAR -> "NEAR"
                    Band.AREA -> "IN AREA"
                    else -> if (running) "CLEAR" else "IDLE"
                }, color = color, fontFamily = Mono, fontWeight = FontWeight.Bold, fontSize = 36.sp)
            Text(
                if (nearest == null) "No law-enforcement signatures detected"
                else "~${nearest.distanceM} m  |  ${nearest.rssi} dBm  |  ${nearest.score}% match",
                color = Dim, fontFamily = Mono, fontSize = 12.sp)
            Spacer(Modifier.height(10.dp))

            Canvas(Modifier.fillMaxWidth().height(200.dp)) {
                val c = Offset(size.width / 2, size.height / 2)
                val r = min(size.width, size.height) / 2 - 4f
                // rings at 15 / 50 / 150 m (log scaled)
                listOf(15.0, 50.0, 150.0).forEach { m ->
                    drawCircle(Dim.copy(alpha = 0.25f), r * radiusFrac(m), c, style = Stroke(1.5f))
                }
                drawLine(Dim.copy(alpha = 0.15f), Offset(c.x - r, c.y), Offset(c.x + r, c.y), 1f)
                drawLine(Dim.copy(alpha = 0.15f), Offset(c.x, c.y - r), Offset(c.x, c.y + r), 1f)
                if (running) {
                    drawArc(
                        Brush.sweepGradient(listOf(Color.Transparent, color.copy(alpha = 0.35f)), c),
                        startAngle = sweep - 70f, sweepAngle = 70f, useCenter = true,
                        topLeft = Offset(c.x - r, c.y - r), size = androidx.compose.ui.geometry.Size(r * 2, r * 2))
                }
                // you
                drawCircle(Color.White, 5f, c)
                // blips: distance is real-ish, bearing is NOT known (stable per-device angle)
                contacts.forEach { k ->
                    val ang = Math.toRadians((abs(k.id.hashCode()) % 360).toDouble())
                    val rad = r * radiusFrac(k.distanceM.toDouble().coerceAtLeast(1.0))
                    val p = Offset(c.x + (cos(ang) * rad).toFloat(), c.y + (sin(ang) * rad).toFloat())
                    val hot = k.score >= Prefs.threshold.value
                    val col = if (hot) color else Dim
                    if (hot) drawCircle(col.copy(alpha = alertPulse), 20f, p)
                    drawCircle(col, if (hot) 8f else 5f, p)
                }
            }
            Text("Rings: 15 / 50 / 150 m.  Bearing is unknown - dots show range only.",
                color = Dim, fontSize = 10.sp, modifier = Modifier.padding(top = 6.dp))
        }
    }

    /** log scale: 1 m -> ~0.1, 150 m -> 1.0 */
    private fun radiusFrac(m: Double): Float =
        (0.1 + 0.9 * (ln(m.coerceAtLeast(1.0)) / ln(150.0))).coerceIn(0.1, 1.0).toFloat()

    @Composable
    private fun ContactRow(c: Contact, hot: Boolean) {
        val accent = when { !hot -> Dim; c.band == Band.IMMEDIATE -> Hot; c.band == Band.NEAR -> Warn; else -> Accent }
        Row(Modifier.fillMaxWidth().clip(RoundedCornerShape(12.dp)).background(Panel)) {
            Box(Modifier.width(4.dp).height(72.dp).background(accent))
            Column(Modifier.padding(12.dp).weight(1f)) {
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                    Text(c.labels.firstOrNull() ?: "Match", color = Color.White,
                        fontWeight = FontWeight.SemiBold, fontSize = 14.sp, modifier = Modifier.weight(1f))
                    Text("${c.score}%", color = accent, fontFamily = Mono, fontWeight = FontWeight.Bold)
                }
                Text("${c.source}  ${c.id}${c.name?.let { "  \"$it\"" } ?: ""}", color = Dim, fontFamily = Mono, fontSize = 11.sp)
                Text("${c.band.label}  |  ~${c.distanceM} m  |  ${c.rssi} dBm", color = accent, fontFamily = Mono, fontSize = 12.sp)
            }
        }
    }

    @Composable
    private fun SettingsDialog(onClose: () -> Unit) {
        AlertDialog(
            onDismissRequest = onClose,
            confirmButton = { TextButton(onClick = onClose) { Text("DONE", color = Accent, fontFamily = Mono) } },
            containerColor = Panel,
            title = { Text("Settings", color = Color.White, fontFamily = Mono) },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text("Alert sensitivity: alert at ${Prefs.threshold.value}% match", color = Color.White, fontSize = 13.sp)
                    Slider(
                        value = Prefs.threshold.value.toFloat(), onValueChange = { Prefs.threshold.value = it.toInt() },
                        valueRange = 20f..90f, colors = SliderDefaults.colors(thumbColor = Accent, activeTrackColor = Accent))
                    Text("Lower = more alerts, more false positives (fleet routers, etc.).", color = Dim, fontSize = 11.sp)
                    ToggleRow("Alert sound", Prefs.sound.value) { Prefs.sound.value = it }
                    ToggleRow("Vibrate", Prefs.vibrate.value) { Prefs.vibrate.value = it }
                    ToggleRow("Keep screen on while scanning", Prefs.keepAwake.value) { Prefs.keepAwake.value = it }
                }
            })
    }

    @Composable
    private fun ToggleRow(label: String, on: Boolean, set: (Boolean) -> Unit) {
        Row(Modifier.fillMaxWidth().clickable { set(!on) }, verticalAlignment = Alignment.CenterVertically) {
            Text(label, color = Color.White, fontSize = 14.sp, modifier = Modifier.weight(1f))
            Switch(checked = on, onCheckedChange = set,
                colors = SwitchDefaults.colors(checkedTrackColor = Accent, checkedThumbColor = Color.Black))
        }
    }
}
