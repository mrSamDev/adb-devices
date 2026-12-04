package dev.devicefarm.sample

import android.app.Activity
import android.content.Intent
import android.os.Bundle
import android.text.TextUtils
import android.widget.Button
import android.widget.TextView

class ProfileActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_profile)

        val username = intent.getStringExtra(EXTRA_USERNAME) ?: getString(R.string.default_username)
        findViewById<TextView>(R.id.profile_display_name).text =
            getString(R.string.profile_display_name, username)

        if (intent.getBooleanExtra(EXTRA_CLIP_BIO, false)) {
            findViewById<TextView>(R.id.profile_bio).apply {
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            }
        }

        findViewById<Button>(R.id.logout_button).setOnClickListener {
            startActivity(
                Intent(this, LoginActivity::class.java)
                    .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP)
            )
            finish()
        }
    }

    companion object {
        const val EXTRA_USERNAME = "username"
        const val EXTRA_CLIP_BIO = "clip_bio"
    }
}
