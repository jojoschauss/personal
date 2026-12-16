package com.example.patrolscope

import kotlinx.coroutines.flow.MutableStateFlow

enum class Source { BLE, WIFI }

data class Contact(
    val id: String,           // MAC / BSSID
    val source: Source,
    val name: String?,
    val labels: List<String>,
    val score: Int,           // 0-100 confidence this is law-enforcement gear
    val rssi: Int,            // smoothed
    val band: Band,
    val distanceM: Int,
    val firstSeen: Long,
    val lastSeen: Long,
)

/** Shared state between ScannerService and the UI. */
object Repo {
    val contacts = MutableStateFlow<List<Contact>>(emptyList())
    val running = MutableStateFlow(false)
    val totalSeen = MutableStateFlow(0)
    val status = MutableStateFlow("Stopped")
}
