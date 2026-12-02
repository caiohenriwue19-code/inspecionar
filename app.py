"""Web wrapper for DOM Field Inspector (reuses inspect_page from inspect_fields.py)."""
import ipaddress
import socket
import threading
from urllib.parse import urlsplit

from flask import Flask, jsonify, render_template_string, request
from playwright.sync_api import sync_playwright

from inspect_fields import INIT_SCRIPT, inspect_page

app = Flask(__name__)
_slot = threading.Semaphore(1)  # one browser at a time (small instances)


def is_public_url(url):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            return False
    return True


PAGE = """<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>DOM Field Inspector</title>
<style>
:root{--bg:#fff;--fg:#1a1a1a;--mut:#666;--card:#f4f4f6;--acc:#4f46e5}
@media(prefers-color-scheme:dark){:root{--bg:#16161a;--fg:#eee;--mut:#999;--card:#222228;--acc:#8b85ff}}
body{margin:0;font:16px system-ui,sans-serif;background:var(--bg);color:var(--fg);padding:20px;max-width:900px;margin:auto}
h1{font-size:1.4rem}p,small{color:var(--mut)}
input,button{font:inherit;padding:12px;border-radius:10px;border:1px solid var(--mut);box-sizing:border-box}
input{width:100%;background:var(--card);color:var(--fg)}
button{background:var(--acc);color:#fff;border:0;margin-top:10px;width:100%}
button:disabled{opacity:.5}
.row{display:flex;gap:10px;align-items:center;margin-top:8px}.row input{width:auto}
.wrap{overflow-x:auto;margin-top:16px}table{border-collapse:collapse;font-size:.85rem;width:100%}
td,th{border-bottom:1px solid var(--card);padding:6px 8px;text-align:left;white-space:nowrap}
code{background:var(--card);padding:1px 5px;border-radius:5px}
#err{color:#d33}
</style></head><body>
<h1>🔎 DOM Field Inspector</h1>
<p>Cole uma URL pública e receba o mapa de todos os campos: inputs, iframes e Shadow DOM, com seletor CSS pronto.</p>
<input id="url" type="url" placeholder="https://exemplo.com/cadastro" inputmode="url">
<div class="row"><input id="vis" type="checkbox"><label for="vis">Só elementos visíveis</label></div>
<button id="go">Inspecionar</button>
<p id="err"></p><small id="meta"></small>
<div class="wrap"><table id="t"></table></div>
<div class="row"><button id="dl" hidden>Baixar JSON</button></div>
<script>
const $=id=>document.getElementById(id);let last=null;
const cols=['kind','tag','type','id','name','label','placeholder','css','frame_path','shadow_hosts'];
$('go').onclick=async()=>{
 $('err').textContent='';$('go').disabled=true;$('go').textContent='Inspecionando...';$('t').innerHTML='';$('dl').hidden=true;
 try{
  const r=await fetch('/api/inspect',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({url:$('url').value.trim(),visible_only:$('vis').checked})});
  const d=await r.json();if(!r.ok)throw new Error(d.error||'Erro');
  last=d;$('meta').textContent=d.elements.length+' elementos em '+d.url;
  const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
  $('t').innerHTML='<tr>'+cols.map(c=>'<th>'+c+'</th>').join('')+'</tr>'+
   d.elements.map(e=>'<tr>'+cols.map(c=>'<td>'+esc(typeof e[c]==='object'?JSON.stringify(e[c]):e[c])+'</td>').join('')+'</tr>').join('');
  $('dl').hidden=false;
 }catch(e){$('err').textContent=e.message}
 $('go').disabled=false;$('go').textContent='Inspecionar';
};
$('dl').onclick=()=>{const a=document.createElement('a');
 a.href=URL.createObjectURL(new Blob([JSON.stringify(last,null,2)],{type:'application/json'}));
 a.download='campos.json';a.click();};
</script></body></html>"""


@app.get("/")
def index():
    return render_template_string(PAGE)


@app.get("/health")
def health():
    return "ok"


@app.post("/api/inspect")
def api_inspect():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not is_public_url(url):
        return jsonify(error="URL inválida ou não pública (use http/https)."), 400
    if not _slot.acquire(blocking=False):
        return jsonify(error="Servidor ocupado, tente de novo em instantes."), 429
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            try:
                ctx = browser.new_context(viewport={"width": 1366, "height": 768})
                ctx.add_init_script(INIT_SCRIPT)
                page = ctx.new_page()
                page.goto(url, timeout=30000, wait_until="load")
                page.wait_for_timeout(3000)
                report = inspect_page(page, include_hidden=not data.get("visible_only"))
                return jsonify(report)
            finally:
                browser.close()
    except Exception as exc:
        return jsonify(error=f"Falha ao abrir a página: {str(exc)[:200]}"), 502
    finally:
        _slot.release()
