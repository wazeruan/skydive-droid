package com.skydivedroid.app

import android.service.quicksettings.Tile
import android.service.quicksettings.TileService

/** Quick Settings tile so you can toggle SkydiveDroid from any app on your S24+. */
class SkydiveTileService : TileService() {

    override fun onStartListening() {
        super.onStartListening()
        qsTile?.apply {
            state = if (SkydiveAccessibilityService.instance != null) Tile.STATE_ACTIVE else Tile.STATE_INACTIVE
            updateTile()
        }
    }

    override fun onClick() {
        super.onClick()
        SkydiveAccessibilityService.instance?.toggleOverlay()
    }
}
