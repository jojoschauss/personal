package com.example.patrolscope

import kotlin.math.pow

enum class Band(val label: String) {
    IMMEDIATE("Immediate  < 15 m"),
    NEAR("Near  15-50 m"),
    AREA("In area  50-150 m"),
    FAR("Far  150 m+")
}

/**
 * RSSI -> rough distance. BLE advertising RSSI is very noisy (one of three
 * advertising channels at a time, body/vehicle shielding, antenna variance),
 * so we smooth with an EMA and report bands, not metres, in the UI.
 */
class ProximityEstimator(
    private val alpha: Double = 0.35,
    private val txPowerAt1m: Int = -59,   // typical BLE; Wi-Fi APs are closer to -40
    private val pathLossExp: Double = 2.6, // 2.0 open air, 3+ cluttered / in-vehicle
) {
    private var smoothed: Double? = null

    fun update(rssi: Int): Double {
        val prev = smoothed
        val next = if (prev == null) rssi.toDouble() else alpha * rssi + (1 - alpha) * prev
        smoothed = next
        return next
    }

    val smoothedRssi: Int? get() = smoothed?.toInt()

    fun distanceMeters(txPower: Int = txPowerAt1m): Double? {
        val r = smoothed ?: return null
        return 10.0.pow((txPower - r) / (10 * pathLossExp))
    }

    fun band(txPower: Int = txPowerAt1m): Band {
        val d = distanceMeters(txPower) ?: return Band.FAR
        return when {
            d < 15 -> Band.IMMEDIATE
            d < 50 -> Band.NEAR
            d < 150 -> Band.AREA
            else -> Band.FAR
        }
    }
}
