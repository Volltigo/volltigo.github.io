package pl.voltigo.mobile;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.view.Gravity;
import android.view.WindowInsets;
import android.webkit.CookieManager;
import android.webkit.WebResourceRequest;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

public final class MainActivity extends Activity {
    private static final String DEFAULT = "https://voltigo-api-production.up.railway.app";
    private SharedPreferences prefs;
    private WebView web;
    private String base;
    private int dp(int n) { return Math.round(n * getResources().getDisplayMetrics().density); }
    private boolean valid(String input) {
        try {
            java.net.URI u = new java.net.URI(input);
            return "https".equalsIgnoreCase(u.getScheme()) && u.getHost()!=null &&
                u.getUserInfo()==null && u.getQuery()==null && u.getFragment()==null &&
                (u.getPath()==null || u.getPath().isEmpty() || "/".equals(u.getPath())) &&
                (u.getPort()==-1 || u.getPort()==443);
        } catch(Exception e) { return false; }
    }
    private boolean sameHost(Uri uri) {
        return "https".equalsIgnoreCase(uri.getScheme()) &&
            Uri.parse(base).getHost().equalsIgnoreCase(uri.getHost()==null?"":uri.getHost()) &&
            (uri.getPort()==-1 || uri.getPort()==443) && uri.getUserInfo()==null;
    }
    private void external(Uri uri) {
        if (!"https".equalsIgnoreCase(uri.getScheme())) return;
        try { startActivity(new Intent(Intent.ACTION_VIEW, uri)); }
        catch(Exception ex) { Toast.makeText(this,"Nie można otworzyć linku",Toast.LENGTH_SHORT).show(); }
    }
    private void button(LinearLayout bar,String text,Runnable action) {
        Button b=new Button(this);
        b.setText(text); b.setTextSize(12); b.setAllCaps(false); b.setMinWidth(0);
        b.setMinimumWidth(0); b.setPadding(dp(4),0,dp(4),0);
        b.setTextColor(Color.WHITE);
        b.setBackgroundTintList(android.content.res.ColorStateList.valueOf(Color.rgb(35,52,72)));
        bar.addView(b,new LinearLayout.LayoutParams(0,dp(48),1));
        b.setOnClickListener(v -> action.run());
    }
    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        prefs=getSharedPreferences("voltigo",MODE_PRIVATE);
        base=prefs.getString("server",DEFAULT);
        if(!valid(base))base=DEFAULT;
        LinearLayout root=new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL); root.setBackgroundColor(Color.rgb(13,22,36));
        root.setOnApplyWindowInsetsListener((v,insets)->{
            v.setPadding(insets.getSystemWindowInsetLeft(),insets.getSystemWindowInsetTop(),
                insets.getSystemWindowInsetRight(),insets.getSystemWindowInsetBottom());
            return insets;
        });
        TextView title=new TextView(this);
        title.setText("VOLTIGO"); title.setTextColor(Color.rgb(255,121,30));
        title.setTextSize(22); title.setGravity(Gravity.CENTER_VERTICAL);
        title.setPadding(dp(14),0,dp(14),0);
        root.addView(title,new LinearLayout.LayoutParams(-1,dp(48)));
        LinearLayout bar=new LinearLayout(this); bar.setOrientation(LinearLayout.HORIZONTAL);
        button(bar,"Panel",()->web.loadUrl(base+"/"));
        button(bar,"Aukcje",()->web.loadUrl(base+"/auto"));
        button(bar,"Zamówienia",()->web.loadUrl(base+"/orders"));
        button(bar,"Odśwież",()->web.reload());
        button(bar,"Serwer",()->serverDialog());
        root.addView(bar,new LinearLayout.LayoutParams(-1,dp(48)));
        web=new WebView(this);
        web.getSettings().setJavaScriptEnabled(true);
        web.getSettings().setDomStorageEnabled(true);
        web.getSettings().setAllowFileAccess(false);
        web.getSettings().setAllowContentAccess(false);
        web.getSettings().setMixedContentMode(android.webkit.WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        web.getSettings().setJavaScriptCanOpenWindowsAutomatically(false);
        web.getSettings().setSupportMultipleWindows(false);
        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web,false);
        web.setWebViewClient(new WebViewClient(){
            @Override public boolean shouldOverrideUrlLoading(WebView w,WebResourceRequest r){
                Uri uri=r.getUrl();
                if(sameHost(uri))return false;
                if(r.isForMainFrame() && r.hasGesture())external(uri);
                return true;
            }
        });
        root.addView(web,new LinearLayout.LayoutParams(-1,0,1));
        setContentView(root);
        web.loadUrl(base+"/");
    }
    private void serverDialog(){
        EditText input=new EditText(this);
        input.setSingleLine(true); input.setInputType(android.text.InputType.TYPE_CLASS_TEXT|android.text.InputType.TYPE_TEXT_VARIATION_URI);
        input.setText(base);
        AlertDialog dialog=new AlertDialog.Builder(this).setTitle("Adres serwera Voltigo")
            .setMessage("Po migracji na OVH wpisz nowy adres HTTPS. Zmieniaj go tylko na zaufany serwer.")
            .setView(input).setNegativeButton("Anuluj",null).setPositiveButton("Zapisz",null).create();
        dialog.setOnShowListener(v->dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(b->{
            String next=input.getText().toString().trim();
            if(!valid(next)){input.setError("Wymagany poprawny adres HTTPS");return;}
            if(next.endsWith("/"))next=next.substring(0,next.length()-1);
            base=next; prefs.edit().putString("server",base).apply();
            web.stopLoading();web.clearHistory();web.loadUrl(base+"/");dialog.dismiss();
        }));
        dialog.show();
    }
    @Override public void onBackPressed(){if(web!=null && web.canGoBack())web.goBack();else super.onBackPressed();}
    @Override protected void onPause(){super.onPause();CookieManager.getInstance().flush();}
    @Override protected void onDestroy(){if(web!=null){web.stopLoading();web.destroy();}super.onDestroy();}
}