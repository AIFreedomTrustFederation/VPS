package org.aift.cloud;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.graphics.Color;
import android.view.Gravity;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.URL;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONObject;

public class AiftCloudActivity extends Activity {
    private static final String ORIGIN = "https://vps.aifreedomtrust.com";
    private TextView status;
    private Button retry, open;
    private int generation;

    @Override protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        layout.setGravity(Gravity.CENTER);
        int p = (int)(24 * getResources().getDisplayMetrics().density);
        layout.setPadding(p,p,p,p);
        layout.setBackgroundColor(Color.rgb(13,23,35));
        TextView title = new TextView(this);
        title.setText("AIFT Cloud"); title.setTextSize(30); title.setTextColor(Color.WHITE);
        layout.addView(title);
        TextView detail = new TextView(this);
        detail.setText("Sovereign Cloud · Remote operator preview\n" + ORIGIN);
        detail.setTextColor(Color.LTGRAY); layout.addView(detail);
        status = new TextView(this); status.setTextColor(Color.WHITE); layout.addView(status);
        retry = new Button(this); retry.setText("Check cloud connection"); layout.addView(retry);
        open = new Button(this); open.setText("Open secure sign-in"); open.setEnabled(false); layout.addView(open);
        retry.setOnClickListener(v -> check());
        open.setOnClickListener(v -> {
            try { startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(ORIGIN + "/login?next=/cloud"))); }
            catch (android.content.ActivityNotFoundException e) { status.setText("No browser available."); }
        });
        setContentView(layout);
        check();
    }

    private void check() {
        final int attempt = ++generation;
        retry.setEnabled(false); open.setEnabled(false);
        status.setText("Checking remote cloud configuration…");
        new Thread(() -> {
            boolean configured = probe();
            runOnUiThread(() -> {
                if (isFinishing() || isDestroyed() || attempt != generation) return;
                retry.setEnabled(true); open.setEnabled(configured);
                status.setText(configured
                    ? "Remote operator preview responded. Sign-in required. Production readiness is not established."
                    : "Cloud preview unavailable or not commissioned. No local runtime was started.");
            });
        }, "aift-cloud-status").start();
    }

    private static boolean probe() {
        HttpsURLConnection c = null;
        try {
            c = (HttpsURLConnection)new URL(ORIGIN + "/api/cloud-status").openConnection();
            c.setInstanceFollowRedirects(false);
            c.setConnectTimeout(5000); c.setReadTimeout(5000);
            c.setUseCaches(false);
            c.setRequestProperty("Accept", "application/json");
            if (c.getResponseCode() != 200) return false;
            String type = c.getContentType();
            if (type == null || !type.split(";")[0].trim().equalsIgnoreCase("application/json")) return false;
            long deadline = android.os.SystemClock.elapsedRealtime() + 5000;
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            try (InputStream in = c.getInputStream()) {
                byte[] buf = new byte[256]; int n;
                while ((n = in.read(buf)) != -1) {
                    if (out.size() + n > 1024 || android.os.SystemClock.elapsedRealtime() > deadline) return false;
                    out.write(buf, 0, n);
                }
            }
            JSONObject j = new JSONObject(out.toString("UTF-8"));
            return j.length() == 4 && "aift-cloud".equals(j.opt("service"))
                && Integer.valueOf(1).equals(j.opt("protocol"))
                && "operator-preview".equals(j.opt("mode"))
                && "configured".equals(j.opt("state"));
        } catch (Exception e) { return false; }
        finally { if (c != null) c.disconnect(); }
    }
}
