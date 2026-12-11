package pl.voltigo.mobile;

import android.app.*;
import android.content.*;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.*;
import android.view.*;
import android.webkit.*;
import android.widget.*;
import org.json.*;
import java.net.URI;
import java.net.URL;
import java.net.HttpURLConnection;
import java.io.*;
import java.text.NumberFormat;
import java.util.Locale;
import java.util.concurrent.Executors;
import java.util.concurrent.ExecutorService;

public final class MainActivity extends Activity {
    private static final String DEFAULT="https://voltigo-api-production.up.railway.app";
    private static final int BG=0xff0b1321, SURFACE=0xff162438, EDGE=0xff263950, TXT=0xfff3f6fa, MUTED=0xffaebdd0, ORANGE=0xffff9a41, GREEN=0xff68dda6, RED=0xffff9b9b;
    private SharedPreferences prefs;
    private LinearLayout root, body, bar;
    private FrameLayout content;
    private TextView heading, connection;
    private WebView web;
    private String base, screen="home";
    private boolean loggingIn=false, busy=false;
    private JSONObject monitor, auto, orders, catalog;
    private String error="";
    private final ExecutorService worker=Executors.newSingleThreadExecutor();
    private final Handler timer=new Handler(Looper.getMainLooper());
    private int generation=0;
    private final Runnable tick=new Runnable(){public void run(){if(!"web".equals(screen))refresh(false);timer.postDelayed(this,45000);}};
    private int dp(float x){return Math.round(x*getResources().getDisplayMetrics().density);}
    private GradientDrawable bg(int color,int border,int radius){GradientDrawable d=new GradientDrawable();d.setColor(color);d.setCornerRadius(dp(radius));if(border!=0)d.setStroke(dp(1),border);return d;}
    private TextView text(String s,int size,int color,boolean bold){TextView t=new TextView(this);t.setText(s);t.setTextSize(size);t.setTextColor(color);t.setGravity(Gravity.START);if(bold)t.setTypeface(Typeface.DEFAULT,Typeface.BOLD);return t;}
    private LinearLayout vertical(){LinearLayout l=new LinearLayout(this);l.setOrientation(1);return l;}
    private LinearLayout horizontal(){LinearLayout l=new LinearLayout(this);l.setOrientation(0);l.setGravity(Gravity.CENTER_VERTICAL);return l;}
    private void gap(LinearLayout l,int n){View v=new View(this);l.addView(v,new LinearLayout.LayoutParams(1,dp(n)));}
    private void line(LinearLayout l){View v=new View(this);v.setBackgroundColor(EDGE);l.addView(v,new LinearLayout.LayoutParams(-1,dp(1)));}
    private void add(LinearLayout l,View v){l.addView(v,new LinearLayout.LayoutParams(-1,-2));}
    private Button btn(String label, boolean primary,Runnable action){Button b=new Button(this);b.setText(label);b.setAllCaps(false);b.setTextSize(15);b.setTextColor(primary?BG:TXT);b.setMinHeight(dp(48));b.setMinimumHeight(dp(48));b.setBackgroundTintList(ColorStateList.valueOf(primary?ORANGE:SURFACE));b.setOnClickListener(v->action.run());return b;}
    private boolean valid(String value){try{URI u=new URI(value);return "https".equalsIgnoreCase(u.getScheme())&&u.getHost()!=null&&u.getUserInfo()==null&&u.getQuery()==null&&u.getFragment()==null&&(u.getPath()==null||u.getPath().isEmpty()||"/".equals(u.getPath()))&&(u.getPort()==-1||u.getPort()==443);}catch(Exception e){return false;}}
    private boolean same(Uri u){return "https".equalsIgnoreCase(u.getScheme())&&Uri.parse(base).getHost().equalsIgnoreCase(u.getHost()==null?"":u.getHost())&&u.getUserInfo()==null&&(u.getPort()==-1||u.getPort()==443);}
    @Override public void onCreate(Bundle b){
        super.onCreate(b);
        prefs=getSharedPreferences("voltigo",MODE_PRIVATE);base=prefs.getString("server",DEFAULT);if(!valid(base))base=DEFAULT;
        getWindow().setStatusBarColor(BG);getWindow().setNavigationBarColor(BG);
        root=vertical();root.setBackgroundColor(BG);
        root.setOnApplyWindowInsetsListener((v,i)->{v.setPadding(i.getSystemWindowInsetLeft(),i.getSystemWindowInsetTop(),i.getSystemWindowInsetRight(),i.getSystemWindowInsetBottom());return i;});
        LinearLayout header=horizontal();header.setPadding(dp(16),dp(10),dp(12),dp(10));
        LinearLayout titles=vertical();heading=text("VOLTIGO",25,ORANGE,true);add(titles,heading);connection=text("Sprawdzam połączenie…",12,MUTED,false);add(titles,connection);
        header.addView(titles,new LinearLayout.LayoutParams(0,-2,1));
        Button reload=btn("Odśwież",false,()->{if("web".equals(screen))web.reload();else refresh(true);});header.addView(reload,new LinearLayout.LayoutParams(-2,-2));add(root,header);line(root);
        content=new FrameLayout(this);root.addView(content,new LinearLayout.LayoutParams(-1,0,1));
        bar=horizontal();bar.setPadding(dp(4),dp(3),dp(4),dp(3));line(root);add(root,bar);
        setContentView(root);setupWeb();show("home");refresh(true);
    }
    private void setupWeb(){
        web=new WebView(this);web.setBackgroundColor(BG);
        web.getSettings().setJavaScriptEnabled(true);web.getSettings().setDomStorageEnabled(true);
        web.getSettings().setAllowFileAccess(false);web.getSettings().setAllowContentAccess(false);web.getSettings().setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        web.getSettings().setJavaScriptCanOpenWindowsAutomatically(false);web.getSettings().setSupportMultipleWindows(false);
        CookieManager.getInstance().setAcceptCookie(true);CookieManager.getInstance().setAcceptThirdPartyCookies(web,false);
        web.setWebViewClient(new WebViewClient(){
            @Override public boolean shouldOverrideUrlLoading(WebView w,WebResourceRequest r){Uri u=r.getUrl();if(same(u))return false;if(r.isForMainFrame()&&r.hasGesture()&&"https".equalsIgnoreCase(u.getScheme()))try{startActivity(new Intent(Intent.ACTION_VIEW,u));}catch(Exception ignored){}return true;}
            @Override public void onPageFinished(WebView w,String url){Uri u=Uri.parse(url);if(!same(u))return;CookieManager.getInstance().flush();if("/login".equals(u.getPath()))loggingIn=true;else if(loggingIn&&("/".equals(u.getPath())||"".equals(u.getPath()))){loggingIn=false;show("home");refresh(true);}}
        });
    }
    private void nav(){bar.removeAllViews();String[] labels={"Pulpit","Aukcje","Zamówienia","Więcej"};String[] ids={"home","offers","orders","settings"};for(int i=0;i<ids.length;i++){final String id=ids[i];TextView t=text(labels[i],13,screen.equals(id)?ORANGE:MUTED,true);t.setGravity(Gravity.CENTER);t.setMinHeight(dp(54));t.setPadding(dp(2),dp(8),dp(2),dp(8));bar.addView(t,new LinearLayout.LayoutParams(0,-2,1));t.setOnClickListener(v->{show(id);refresh(false);});}}
    private void show(String name){screen=name;content.removeAllViews();heading.setText("VOLTIGO");nav();if("web".equals(name)){content.addView(web,new FrameLayout.LayoutParams(-1,-1));return;}ScrollView scroll=new ScrollView(this);scroll.setFillViewport(true);body=vertical();body.setPadding(dp(16),dp(16),dp(16),dp(22));scroll.addView(body);content.addView(scroll,new FrameLayout.LayoutParams(-1,-1));render();}
    private void open(String path){show("web");web.loadUrl(base+path);}
    private JSONObject sub(JSONObject o,String k){return o==null?null:o.optJSONObject(k);}
    private long num(JSONObject o,String k){return o==null||!o.has(k)||o.isNull(k)?-1:o.optLong(k,-1);}
    private String fmt(long n){return n<0?"—":NumberFormat.getIntegerInstance(new Locale("pl","PL")).format(n);}
    private String value(JSONObject o,String k){return fmt(num(o,k));}
    private JSONObject local(){return sub(monitor,"local");}
    private JSONObject queue(){return sub(local(),"queue_status");}
    private JSONObject allegro(){return sub(monitor,"allegro");}
    private JSONObject counts(){return sub(allegro(),"counts");}
    private String active(){return value(counts(),"ACTIVE");}
    private String blocked(){return queue()==null?"—":fmt(queue().optLong("blocked",0));}
    private String queued(){JSONObject q=queue();if(q==null)return "—";return fmt(q.optLong("draft",0)+q.optLong("ready",0)+q.optLong("processing",0)+q.optLong("retry",0)+q.optLong("publishing",0));}
    private void label(String s){add(body,text(s,21,TXT,true));gap(body,6);}
    private void note(String s){add(body,text(s,14,MUTED,false));gap(body,10);}
    private LinearLayout card(String title,String value,String note,int accent,Runnable action){
        LinearLayout l=vertical();l.setBackground(bg(SURFACE,EDGE,16));l.setPadding(dp(14),dp(14),dp(14),dp(14));l.setMinimumHeight(dp(116));
        add(l,text(title,15,MUTED,true));gap(l,8);add(l,text(value,27,accent,true));gap(l,5);if(!note.isEmpty())add(l,text(note,13,MUTED,false));
        if(action!=null){l.setClickable(true);l.setFocusable(true);l.setContentDescription(title+", "+value+", "+note+". Otwórz");l.setOnClickListener(v->action.run());}return l;
    }
    private void pair(View a,View b){LinearLayout row=horizontal();row.setGravity(Gravity.TOP);LinearLayout.LayoutParams p=new LinearLayout.LayoutParams(0,-2,1);p.setMargins(0,0,dp(6),0);row.addView(a,p);LinearLayout.LayoutParams q=new LinearLayout.LayoutParams(0,-2,1);q.setMargins(dp(6),0,0,0);row.addView(b,q);add(body,row);gap(body,12);}
    private void section(String title,String desc,Runnable action){LinearLayout l=horizontal();l.setBackground(bg(SURFACE,EDGE,14));l.setPadding(dp(14),dp(15),dp(14),dp(15));LinearLayout a=vertical();add(a,text(title,17,TXT,true));gap(a,3);add(a,text(desc,13,MUTED,false));l.addView(a,new LinearLayout.LayoutParams(0,-2,1));TextView arrow=text("›",27,ORANGE,true);l.addView(arrow);l.setClickable(true);l.setFocusable(true);l.setOnClickListener(v->action.run());add(body,l);gap(body,10);}
    private void render(){
        if(body==null||"web".equals(screen))return;body.removeAllViews();
        if(!error.isEmpty()){TextView e=text(error,14,RED,true);e.setPadding(dp(12),dp(12),dp(12),dp(12));e.setBackground(bg(SURFACE,EDGE,12));add(body,e);gap(body,10);if(error.contains("Zaloguj")){add(body,btn("Zaloguj się",true,()->{loggingIn=true;open("/login");}));gap(body,10);}}
        switch(screen){
        case "home":
            label("Pulpit firmy");note("Najważniejsze dane w jednym miejscu.");
            String stamp=allegro()==null?"":allegro().optString("fetched_at","");
            pair(card("Aktywne aukcje",active(),"Kliknij, aby zobaczyć listę",GREEN,()->open("/offers?status=ACTIVE")),card("Zamówienia",value(local(),"orders"),"Łącznie w systemie",ORANGE,()->show("orders")));
            pair(card("Produkty",value(local(),"products"),"Katalog HomeScreen",TXT,()->show("products")),card("Zablokowane",blocked(),"Wymagają uwagi",RED,()->show("automation")));
            label("Zarządzaj");section("Sprzedaż i zysk","Przegląd finansów",()->show("sales"));section("Automatyzacje","Status kolejki i błędy",()->show("automation"));section("Ustawienia","Integracje, serwer, wylogowanie",()->show("settings"));
            if(!stamp.isEmpty()&&!"null".equals(stamp))note("Odczyt Allegro: "+stamp);break;
        case "offers":
            label("Aukcje Allegro");note("Kliknij licznik, aby zobaczyć listę ofert.");
            JSONObject pace=sub(monitor,"throughput");
            add(body,card("Tempo netto aktywnych",value(pace,"net_per_hour")+" / h","Cel 1000/h • przyrost aktywnych ofert",ORANGE,()->open("/offers")));gap(body,12);
            add(body,card("Wszystkie oferty","Otwórz","Pełna lista Allegro",TXT,()->open("/offers?status=ALL")));gap(body,12);
            pair(card("Aktywne",active(),"Opublikowane",GREEN,()->open("/offers?status=ACTIVE")),card("Nieaktywne",value(counts(),"INACTIVE"),"Szkice",TXT,()->open("/offers?status=INACTIVE")));
            pair(card("Zakończone",value(counts(),"ENDED"),"Otwórz listę",TXT,()->open("/offers?status=ENDED")),card("Aktywowane",value(counts(),"ACTIVATING"),"Otwórz listę",ORANGE,()->open("/offers?status=ACTIVATING")));
            pair(card("W kolejce",queued(),"Szkice i przetwarzanie",ORANGE,null),card("Zablokowane",blocked(),"Lokalna kolejka",RED,null));
            section("Szczegóły aukcji","Kolejka, przyczyny i ostatnie operacje",()->open("/auto"));section("Monitoring Allegro","Aktualny odczyt z serwera",()->open("/monitor"));break;
        case "orders":
            label("Zamówienia");note("Licznik wszystkich zamówień zapisanych w Voltigo.");
            add(body,card("Zamówienia łącznie",value(orders,"count"),"Nie jest to liczba nowych zamówień",ORANGE,null));gap(body,12);
            JSONArray rows=orders==null?null:orders.optJSONArray("orders");
            if(rows!=null){if(rows.length()==0)note("Brak zapisanych zamówień.");for(int i=0;i<Math.min(10,rows.length());i++){JSONObject x=rows.optJSONObject(i);if(x==null)continue;String status=x.optString("status","");section("Zamówienie "+x.optString("id",""),"Status: "+translate(status),()->open("/orders"));}}
            section("Wszystkie zamówienia","Szczegóły i obsługa",()->open("/orders"));section("Wysyłka HomeScreen","Etykiety i ustawienia dostawy",()->open("/homescreen"));break;
        case "products":
            label("Produkty");add(body,card("Katalog HomeScreen",value(catalog,"count"),catalog!=null&&catalog.optBoolean("running")?"Synchronizacja w toku":"Liczba produktów w bazie",ORANGE,null));gap(body,12);section("Przeglądaj produkty","Wyszukaj SKU, EAN lub nazwę",()->open("/catalog"));break;
        case "automation":
            label("Automatyzacje");note("Procesy pracują na serwerze, niezależnie od telefonu.");
            String state=auto==null?"—":auto.optBoolean("worker_active")?"Pracuje":"Brak aktywnej partii";
            add(body,card("Automat szkiców",state,"Status bieżącego procesu",auto!=null&&auto.optBoolean("worker_active")?GREEN:TXT,null));gap(body,12);
            pair(card("W kolejce",queued(),"Produkty do obsługi",ORANGE,null),card("Zablokowane",blocked(),"Sprawdź przyczyny",RED,null));
            JSONArray rs=auto==null?null:auto.optJSONArray("blocked_reasons");if(rs!=null&&rs.length()>0){label("Najczęstsze przyczyny");for(int i=0;i<Math.min(6,rs.length());i++){JSONObject x=rs.optJSONObject(i);if(x!=null)section(fmt(x.optLong("count"))+" produktów",x.optString("reason"),()->open("/auto"));}}
            section("Pełny monitoring","Aukcje i stan systemu",()->open("/monitor"));section("Szczegóły automatu","Pełna kolejka",()->open("/auto"));break;
        case "sales":
            label("Sprzedaż i zysk");note("Kwoty będą dostępne po wdrożeniu rozliczeń na serwerze.");
            pair(card("Obrót","—","Brak danych finansowych",TXT,null),card("Zysk","—","Brak danych o kosztach",TXT,null));
            section("Model biznesowy","Rentowność i strategia cenowa",()->open("/business"));section("Zamówienia","Przejdź do sprzedaży",()->show("orders"));section("Ustawienia Allegro","Połączenie i cenniki",()->open("/allegro"));break;
        default:
            label("Ustawienia");section("Produkty","Katalog HomeScreen",()->show("products"));section("Automatyzacje","Kolejka i błędy",()->show("automation"));section("Sprzedaż i zysk","Przegląd finansów",()->show("sales"));section("Integracja Allegro","Połączenie konta",()->open("/allegro"));section("HomeScreen","Zamówienia i etykiety",()->open("/homescreen"));section("Adres serwera",Uri.parse(base).getHost(),()->serverDialog());section("Pełny panel","Wszystkie funkcje serwera",()->open("/"));section("Wyloguj","Zakończ sesję na tym telefonie",()->new AlertDialog.Builder(this).setTitle("Wylogować się?").setNegativeButton("Anuluj",null).setPositiveButton("Wyloguj",(d,w)->{generation++;clear();loggingIn=true;open("/logout");}).show());note("Voltigo 3.0 • Android");break;
        }
    }
    private String translate(String s){switch(s.toUpperCase(Locale.ROOT)){case "NEW":return "Nowe";case "READY_FOR_PROCESSING":return "Gotowe do realizacji";case "SENT":return "Wysłane";case "CANCELLED":return "Anulowane";case "PAID":return "Opłacone";default:return s.isEmpty()?"Nieznany":s;}}
    private void clear(){monitor=auto=orders=catalog=null;error="";busy=false;}
    private static class AuthException extends IOException{}
    private JSONObject get(String origin,String path,String cookie)throws Exception{
        HttpURLConnection c=(HttpURLConnection)new URL(origin+path).openConnection();try{c.setInstanceFollowRedirects(false);c.setConnectTimeout(8000);c.setReadTimeout(10000);c.setRequestProperty("Accept","application/json");if(cookie!=null&&!cookie.isEmpty())c.setRequestProperty("Cookie",cookie);int status=c.getResponseCode();if(status==401||status==403||status==302||status==303)throw new AuthException();if(status!=200)throw new IOException("HTTP "+status);try(InputStream in=c.getInputStream();ByteArrayOutputStream out=new ByteArrayOutputStream()){byte[] b=new byte[4096];int n;while((n=in.read(b))!=-1){if(out.size()+n>1000000)throw new IOException("Za duża odpowiedź");out.write(b,0,n);}return new JSONObject(out.toString("UTF-8"));}}finally{c.disconnect();}
    }
    private void refresh(boolean user){
        if(busy||isFinishing()||isDestroyed()||"web".equals(screen))return;busy=true;final int g=generation;final String origin=base,cookie=CookieManager.getInstance().getCookie(base+"/");connection.setText("Odświeżanie danych…");
        worker.execute(()->{JSONObject m=null,a=null,o=null,c=null;String err="";boolean auth=false;
            try{m=get(origin,"/api/monitor/status",cookie);}catch(AuthException ex){auth=true;}catch(Exception ex){err="Nie można odczytać danych z serwera. Spróbuj ponownie.";}
            if(m!=null){try{a=get(origin,"/api/auto/status",cookie);}catch(Exception ignored){}try{o=get(origin,"/api/orders/status",cookie);}catch(Exception ignored){}try{c=get(origin,"/api/catalog/status",cookie);}catch(Exception ignored){}}
            final JSONObject fm=m,fa=a,fo=o,fc=c;final String fe=err;final boolean need=auth;
            runOnUiThread(()->{if(isDestroyed()||g!=generation)return;busy=false;if(need){clear();error="Zaloguj się, aby zobaczyć swoje dane.";connection.setText("Wymagane logowanie");if(user&&!"web".equals(screen)){loggingIn=true;open("/login");return;}}else if(fm!=null){monitor=fm;auto=fa;orders=fo;catalog=fc;JSONObject snap=sub(fm,"allegro");boolean stale=snap!=null&&!snap.isNull("error")&&!snap.optString("error","").isEmpty();error=stale?"Allegro: ostatni odczyt może być nieaktualny.":"";connection.setText(stale?"Serwer dostępny • sprawdź Allegro":"Połączono z Voltigo");connection.setTextColor(stale?ORANGE:GREEN);}else{error=fe+(monitor!=null?" Wyświetlam ostatnie dane.":"");connection.setText("Brak aktualnego odczytu");connection.setTextColor(RED);}render();});
        });
    }
    private void serverDialog(){EditText input=new EditText(this);input.setSingleLine(true);input.setInputType(17);input.setText(base);AlertDialog d=new AlertDialog.Builder(this).setTitle("Adres serwera").setMessage("Zmieniaj wyłącznie na zaufany adres HTTPS swojego Voltigo.").setView(input).setNegativeButton("Anuluj",null).setPositiveButton("Zapisz",null).create();d.setOnShowListener(v->d.getButton(-1).setOnClickListener(b->{String n=input.getText().toString().trim();if(!valid(n)){input.setError("Wpisz poprawny adres HTTPS");return;}if(n.endsWith("/"))n=n.substring(0,n.length()-1);base=n;prefs.edit().putString("server",base).apply();generation++;clear();web.stopLoading();web.clearHistory();d.dismiss();show("home");refresh(true);}));d.show();}
    @Override public void onBackPressed(){if("web".equals(screen)||!"home".equals(screen)){show("home");refresh(false);}else super.onBackPressed();}
    @Override protected void onResume(){super.onResume();timer.removeCallbacks(tick);timer.postDelayed(tick,45000);if(content!=null)refresh(false);}
    @Override protected void onPause(){super.onPause();timer.removeCallbacks(tick);CookieManager.getInstance().flush();}
    @Override protected void onDestroy(){timer.removeCallbacks(tick);worker.shutdownNow();if(web!=null){web.stopLoading();web.destroy();}super.onDestroy();}
}