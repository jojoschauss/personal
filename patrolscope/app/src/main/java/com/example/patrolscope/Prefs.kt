package com.example.patrolscope

import android.content.Context
import android.content.SharedPreferences
import androidx.compose.runtime.mutableStateOf

/** Tiny settings store shared by the UI and the scanner service. */
object Prefs {
    private lateinit var sp: SharedPreferences

    val threshold = mutableStateOf(50)      // match score needed to alert
    val sound = mutableStateOf(true)
    val vibrate = mutableStateOf(true)
    val keepAwake = mutableStateOf(true)

    fun init(ctx: Context) {
        if (::sp.isInitialized) return
        sp = ctx.applicationContext.getSharedPreferences("patrolscope", Context.MODE_PRIVATE)
        threshold.value = sp.getInt("threshold", 50)
        sound.value = sp.getBoolean("sound", true)
        vibrate.value = sp.getBoolean("vibrate", true)
        keepAwake.value = sp.getBoolean("keepAwake", true)
    }

    fun save() {
        sp.edit()
            .putInt("threshold", threshold.value)
            .putBoolean("sound", sound.value)
            .putBoolean("vibrate", vibrate.value)
            .putBoolean("keepAwake", keepAwake.value)
            .apply()
    }
}
