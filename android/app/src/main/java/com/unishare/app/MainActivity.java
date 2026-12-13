package com.unishare.app;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.SharedPreferences;
import android.os.Bundle;
import android.view.KeyEvent;
import android.webkit.CookieManager;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.Toast;

/**
 * UniShare Android 壳：WebView 加载自有服务器上的 UniShare 页面。
 * 首次启动填写服务器地址（例如 http://192.168.1.10:8765 或 https://example.com），
 * 长按返回键可重新设置地址。地址保存在 SharedPreferences。
 */
public class MainActivity extends Activity {
    private static final String PREFS = "unishare";
    private static final String KEY_URL = "server_url";
    private WebView web;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        web = new WebView(this);
        setContentView(web);

        WebSettings ws = web.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setDatabaseEnabled(true);
        ws.setCacheMode(WebSettings.LOAD_DEFAULT);
        ws.setLoadWithOverviewMode(true);
        ws.setUseWideViewPort(true);
        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, true);
        web.setWebViewClient(new WebViewClient());
        web.setWebChromeClient(new WebChromeClient());

        String url = getSharedPreferences(PREFS, MODE_PRIVATE)
                .getString(KEY_URL, "");
        if (url == null || url.isEmpty()) {
            showUrlDialog(true);
        } else {
            web.loadUrl(url);
        }
    }

    private void showUrlDialog(boolean first) {
        EditText input = new EditText(this);
        input.setHint("http://192.168.1.10:8765");
        String cur = getSharedPreferences(PREFS, MODE_PRIVATE)
                .getString(KEY_URL, "");
        if (cur != null && !cur.isEmpty()) input.setText(cur);
        new AlertDialog.Builder(this)
                .setTitle("UniShare 服务器地址")
                .setMessage(first
                        ? "填写你部署的 UniShare 服务地址（电脑/服务器的 IP 或域名 + 端口）。"
                        : "修改服务器地址，保存后重新加载。")
                .setView(input)
                .setPositiveButton("保存", (d, w) -> {
                    String v = input.getText().toString().trim();
                    if (v.isEmpty()) {
                        Toast.makeText(this, "地址不能为空", Toast.LENGTH_SHORT).show();
                        showUrlDialog(first);
                        return;
                    }
                    if (!v.startsWith("http://") && !v.startsWith("https://")) {
                        v = "http://" + v;
                    }
                    SharedPreferences.Editor e =
                            getSharedPreferences(PREFS, MODE_PRIVATE).edit();
                    e.putString(KEY_URL, v).apply();
                    web.loadUrl(v);
                })
                .setCancelable(!first)
                .show();
    }

    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        if (keyCode == KeyEvent.KEYCODE_BACK) {
            if (event.getRepeatCount() > 0) {
                // 长按返回：重新设置服务器地址
                showUrlDialog(false);
                return true;
            }
            if (web.canGoBack()) {
                web.goBack();
                return true;
            }
        }
        return super.onKeyDown(keyCode, event);
    }

    @Override
    protected void onPause() {
        CookieManager.getInstance().flush();
        super.onPause();
    }
}
