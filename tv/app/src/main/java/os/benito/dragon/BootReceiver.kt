package os.benito.dragon

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/** Starts the overlay badge service after boot. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action == Intent.ACTION_BOOT_COMPLETED) BadgeService.start(context)
    }
}
