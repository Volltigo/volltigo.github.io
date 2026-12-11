"""Authenticated paginated seller-offer browser and persistent throughput history."""
import time
from flask import jsonify,render_template_string,request
from catalog import db
from saleplan import allegro_get

STATES=("ACTIVE","ACTIVATING","INACTIVE","ENDED")
PAGE_SIZE=100
def init(c):
    c.execute("CREATE TABLE IF NOT EXISTS voltigo_active_history (ts INTEGER PRIMARY KEY, active INTEGER NOT NULL)")
    c.commit()

def record_active(active,now=None):
    if not isinstance(active,int) or isinstance(active,bool) or active<0:
        return
    now=int(time.time() if now is None else now)
    with db() as c:
        init(c)
        c.execute("INSERT OR REPLACE INTO voltigo_active_history VALUES (?,?)",(now,active))
        c.execute("DELETE FROM voltigo_active_history WHERE ts<?",(now-86400*2,))
        c.commit()

def rate(c,now):
    init(c)
    last=c.execute("SELECT ts,active FROM voltigo_active_history ORDER BY ts DESC LIMIT 1").fetchone()
    if not last or now-last[0]>180:
        return {"net_per_hour":None,"net_change":None,"minutes":0,"stale":True}
    first=c.execute("SELECT ts,active FROM voltigo_active_history WHERE ts>=? AND ts<=? ORDER BY ts LIMIT 1",(last[0]-3600,last[0]-60)).fetchone()
    if not first:
        return {"net_per_hour":None,"net_change":None,"minutes":0,"stale":False}
    elapsed=last[0]-first[0]
    change=last[1]-first[1]
    return {"net_per_hour":round(change*3600/elapsed,1),"net_change":change,
            "minutes":round(elapsed/60,1),"stale":False,"checked_at":last[0]}

def throughput():
    with db() as c:
        return rate(c,int(time.time()))

def offer_page(token,status,offset):
    params={"limit":PAGE_SIZE,"offset":offset}
    if status!="ALL":
        params["publication.status"]=status
    code,payload=allegro_get(token,"/sale/offers",params)
    if code!=200 or not isinstance(payload.get("offers"),list):
        return None,code
    result=[]
    for o in payload["offers"]:
        oid=str(o.get("id") or "")
        if not oid.isdigit():
            continue
        price=(o.get("sellingMode") or {}).get("price") or {}
        result.append({"id":oid,"name":str(o.get("name") or ""),"sku":str((o.get("external") or {}).get("id") or ""),
                       "status":str((o.get("publication") or {}).get("status") or ""),
                       "price":price.get("amount"),"currency":price.get("currency"),
                       "stock":(o.get("stock") or {}).get("available")})
    total=payload.get("totalCount")
    if not isinstance(total,int) or isinstance(total,bool):
        total=None
    n=len(payload["offers"])
    return {"offers":result,"total":total,"offset":offset,
            "next_offset":offset+n if n==PAGE_SIZE and (total is None or offset+n<total) else None},200

PAGE="""<!doctype html><html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Voltigo — Oferty</title><style>
*{box-sizing:border-box}body{background:#0d1624;color:#edf6ff;font:16px system-ui;margin:16px}main{max-width:980px;margin:auto}a{color:#a6e2ff}h1{font-size:26px}.card{background:#19283b;border:1px solid #34506b;border-radius:12px;padding:14px;margin:9px 0}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px}.grid a{text-decoration:none;color:#edf6ff}.grid strong{display:block;font-size:26px;margin-top:5px}.grid a.sel{border:2px solid #f47a19}small{color:#a9bfd5}button{background:#f47a19;color:#0d1624;border:0;border-radius:8px;padding:12px;font-weight:bold;margin:5px}button:disabled{opacity:.5}.line{display:flex;justify-content:space-between;gap:10px;align-items:start}.name{overflow-wrap:anywhere;flex:1}.price{white-space:nowrap}#items a{display:inline-block;margin-top:8px}.muted{color:#abc0d5}</style></head><body><main>
<a href="/">Pulpit</a> · <a href="/monitor">Monitoring</a><h1>Oferty Allegro</h1>
<div class="card"><small>Tempo netto — przyrost aktywnych ofert</small><h2 id="rate">— / h</h2><p id="rateNote" class="muted">Pomiar po potwierdzonych odczytach Allegro.</p></div>
<div class="grid" id="tabs"></div><p id="note">Pobieram oferty...</p><div id="items"></div>
<button id="more" onclick="loadPage(false)">Pokaż kolejne 100</button><button onclick="reloadList()">Odśwież listę</button>
<script>
const labels={ALL:"Wszystkie",ACTIVE:"Aktywne",ACTIVATING:"Aktywowane",INACTIVE:"Szkice",ENDED:"Zakończone"};
const qs=new URLSearchParams(location.search);let state=qs.get('status')||'ALL';if(!(state in labels))state='ALL';
let offset=0, busy=false, shown=0;const seen=new Set(), el=id=>document.getElementById(id);const fmt=x=>x==null?'—':Number(x).toLocaleString('pl-PL');
for(const [k,v] of Object.entries(labels)){const a=document.createElement('a');a.className='card'+(state===k?' sel':'');a.href='/offers?status='+k;const s=document.createElement('small');s.textContent=v;const n=document.createElement('strong');n.id='count'+k;n.textContent='—';a.append(s,n);el('tabs').append(a)}
async function counters(){try{const r=await fetch('/api/monitor/status');if(!r.ok)throw Error();const d=await r.json(), counts=d.allegro?.counts||{}, t=d.throughput||{};for(const k of Object.keys(labels)){el('count'+k).textContent=fmt(k==='ALL'?(Object.keys(counts).length===4?Object.values(counts).reduce((a,b)=>a+b,0):null):counts[k])}el('rate').textContent=t.net_per_hour==null?'— / h':fmt(t.net_per_hour)+' / h';el('rateNote').textContent=t.stale?'Brak świeżego odczytu Allegro':t.minutes?'Zmiana netto '+fmt(t.net_change)+' w '+fmt(t.minutes)+' min. Cel 1000/h.':'Zbieranie pierwszych odczytów.'}catch(e){el('rateNote').textContent='Nie udało się odczytać licznika.'}}
function text(tag,value,cls){const e=document.createElement(tag);e.textContent=value;if(cls)e.className=cls;return e}
async function loadPage(reset){if(busy||offset===null)return;busy=true;el('more').disabled=true;try{const r=await fetch('/api/offers?status='+state+'&offset='+offset);const d=await r.json();if(!r.ok)throw Error(d.error||'Błąd odczytu');for(const o of d.offers){if(seen.has(o.id))continue;seen.add(o.id);const c=document.createElement('div');c.className='card';const line=document.createElement('div');line.className='line';line.append(text('b',o.name,'name'),text('b',(o.price??'—')+' '+(o.currency||''),'price'));c.append(line,text('small',labels[o.status]||o.status),text('div','SKU '+o.sku+' · ID '+o.id+' · Stan '+(o.stock??'—'),'muted'));if(o.status==='ACTIVE'){const a=document.createElement('a');a.href='https://allegro.pl/oferta/'+o.id;a.target='_blank';a.rel='noopener';a.textContent='Otwórz aukcję';c.append(a)}el('items').append(c);shown++}offset=d.next_offset;el('note').textContent=labels[state]+': wyświetlono '+fmt(shown)+' z '+fmt(d.total)+(offset===null?' · koniec listy':'');}catch(e){el('note').textContent='Błąd: '+e.message+' — ponów odczyt.'}finally{busy=false;el('more').disabled=offset===null;el('more').hidden=offset===null}}
function reloadList(){if(busy)return;offset=0;shown=0;seen.clear();el('items').replaceChildren();loadPage(true);counters()}
counters();loadPage(false);setInterval(counters,15000)
</script></main></body></html>"""

def register_offers(app,protected,valid_token):
    @app.get("/offers")
    @protected
    def offers_page():
        return render_template_string(PAGE)
    @app.get("/api/offers")
    @protected
    def offers_api():
        status=request.args.get("status","ALL")
        try: offset=int(request.args.get("offset","0"))
        except ValueError: return jsonify(error="Niepoprawna strona"),400
        if status not in (*STATES,"ALL") or not 0<=offset<=200000:
            return jsonify(error="Niepoprawny filtr lub strona"),400
        token=valid_token()
        if not token:return jsonify(error="Brak połączenia Allegro"),503
        try:
            result,code=offer_page(token,status,offset)
        except Exception:
            return jsonify(error="Chwilowy błąd połączenia z Allegro"),503
        return jsonify(result) if result is not None else (jsonify(error="Allegro HTTP "+str(code)),503)
