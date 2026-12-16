package com.example.patrolscope

import android.content.Context
import org.json.JSONObject

data class Hit(val label: String, val weight: Int)

/** Loads signatures.json and scores BLE / Wi-Fi observations. */
class SignatureDb(ctx: Context) {
    private val root = JSONObject(
        ctx.assets.open("signatures.json").bufferedReader().use { it.readText() }
    )
    private val ble = root.getJSONObject("ble")
    private val wifi = root.getJSONObject("wifi")

    private fun JSONObject.items(key: String): List<JSONObject> {
        val arr = optJSONArray(key) ?: return emptyList()
        return (0 until arr.length()).map { arr.getJSONObject(it) }
    }

    private fun parseInt(s: String): Int =
        if (s.startsWith("0x", true)) s.substring(2).toInt(16) else s.toInt()

    fun matchBle(
        mac: String,
        name: String?,
        manufacturerIds: Set<Int>,
        serviceUuid16s: Set<Int>,
    ): List<Hit> {
        val hits = mutableListOf<Hit>()
        ble.items("manufacturerIds").forEach {
            if (parseInt(it.getString("id")) in manufacturerIds)
                hits += Hit(it.getString("label"), it.getInt("weight"))
        }
        ble.items("serviceUuids16").forEach {
            if (parseInt(it.getString("id")) in serviceUuid16s)
                hits += Hit(it.getString("label"), it.getInt("weight"))
        }
        ble.items("oui").forEach {
            if (mac.startsWith(it.getString("prefix"), true))
                hits += Hit(it.getString("label"), it.getInt("weight"))
        }
        if (name != null) ble.items("nameContains").forEach {
            if (name.contains(it.getString("text"), true))
                hits += Hit(it.getString("label"), it.getInt("weight"))
        }
        return hits
    }

    fun matchWifi(bssid: String, ssid: String?): List<Hit> {
        val hits = mutableListOf<Hit>()
        wifi.items("oui").forEach {
            if (bssid.startsWith(it.getString("prefix"), true))
                hits += Hit(it.getString("label"), it.getInt("weight"))
        }
        if (!ssid.isNullOrBlank()) wifi.items("ssidContains").forEach {
            if (ssid.contains(it.getString("text"), true))
                hits += Hit(it.getString("label"), it.getInt("weight"))
        }
        return hits
    }

    companion object {
        /** Combine hits: strongest hit plus diminishing bonus for each corroborating hit. */
        fun score(hits: List<Hit>): Int {
            if (hits.isEmpty()) return 0
            val sorted = hits.map { it.weight }.sortedDescending()
            var s = sorted[0].toDouble()
            for (i in 1 until sorted.size) s += (100 - s) * (sorted[i] / 100.0) * 0.5
            return s.toInt().coerceIn(0, 100)
        }
    }
}
