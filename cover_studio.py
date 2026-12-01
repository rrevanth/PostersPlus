"""Cover Studio: a small test bench for /cover and the short preset URLs, at /cover/studio.

Gated behind Authelia by Traefik (UI path), so it may hand the page the instance access key for its previews,
the same way the admin dashboard does.
"""
from __future__ import annotations

import json

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter()

_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Cover Studio · Posters+</title>
<style>
:root{--bg:#0e0f12;--panel:#16181d;--line:#262932;--text:#e9eaee;--mute:#9aa0ad;--acc:#d9b45a}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 Inter,system-ui,sans-serif}
header{display:flex;gap:16px;align-items:center;padding:14px 22px;border-bottom:1px solid var(--line)}
header h1{font-size:16px;margin:0;font-weight:650}header nav{display:flex;gap:6px;margin-left:auto}
.tab{background:none;border:1px solid var(--line);color:var(--mute);padding:6px 12px;border-radius:999px;cursor:pointer}
.tab.on{color:var(--text);border-color:var(--acc)}
main{display:grid;grid-template-columns:380px 1fr;min-height:calc(100vh - 53px)}
aside{border-right:1px solid var(--line);padding:16px 18px;overflow:auto;max-height:calc(100vh - 53px)}
section{margin-bottom:18px}h2{font-size:11px;letter-spacing:.12em;text-transform:uppercase;color:var(--mute);margin:0 0 8px}
label{display:block;font-size:12px;color:var(--mute);margin:8px 0 3px}
input,select,textarea{width:100%;background:var(--panel);border:1px solid var(--line);color:var(--text);border-radius:8px;padding:7px 9px;font:inherit}
textarea{min-height:56px;resize:vertical}.row{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.seg{display:flex;gap:4px;flex-wrap:wrap}.seg button{flex:1;background:var(--panel);border:1px solid var(--line);color:var(--mute);border-radius:8px;padding:6px;cursor:pointer}
.seg button.on{color:var(--text);border-color:var(--acc)}
input[type=range]{padding:0}input[type=color]{padding:2px;height:34px}
.stage{display:flex;flex-direction:column;align-items:center;justify-content:center;padding:28px;gap:14px}
.frame{background:#000;border-radius:14px;overflow:hidden;box-shadow:0 20px 60px #0008;position:relative}
.frame img{display:block;max-width:min(980px,62vw);max-height:72vh}
.frame.busy::after{content:"Rendering…";position:absolute;left:12px;bottom:10px;background:#000a;padding:3px 8px;border-radius:6px;font-size:12px}
.url{width:min(980px,62vw);display:flex;gap:8px}.url input{font:12px ui-monospace,monospace;color:var(--mute)}
.btn{background:var(--acc);color:#111;border:0;border-radius:8px;padding:8px 14px;font-weight:600;cursor:pointer;white-space:nowrap}
.err{color:#ff8a80;font-size:12px;min-height:16px}.hide{display:none}.hint{font-size:11px;color:var(--mute)}
</style></head><body>
<header><h1>Cover Studio</h1><span class="hint">/cover · /p short URLs · art variants</span>
<nav><button class="tab on" data-tab="cover">Folder covers</button><button class="tab" data-tab="art">Title art</button><button class="tab" data-tab="manifest">From a manifest</button></nav></header>
<main><aside>
<div id="t-cover">
<section><h2>Shape</h2><div class="seg" data-k="shape"><button data-v="landscape" class="on">Landscape</button><button data-v="poster">Poster</button><button data-v="square">Square</button></div></section>
<section><h2>Look</h2><div class="seg" data-k="look"><button data-v="" class="on">Hoard</button><button data-v="betterer">betterer</button></div>
<label>Style</label><select data-k="style"><option>carousel</option><option>fanart</option><option>person</option><option>country</option></select>
<label>Carousel</label><div class="seg" data-k="carousel"><button data-v="right" class="on">Right</button><button data-v="left">Left</button><button data-v="full">Full</button></div>
<label>Tiles</label><div class="seg" data-k="tile"><button data-v="" class="on">Posters</button><button data-v="wide">16:9 stills</button></div>
<div class="row"><div><label>Angle <span id="v-angle">20</span></label><input type="range" min="-45" max="45" value="20" data-k="angle"></div>
<div><label>Tile size <span id="v-tile_w">auto</span></label><input type="range" min="0" max="80" value="0" data-k="tile_w" data-scale=".01"></div></div></section>
<section><h2>Carousel source</h2><select id="srcKind"><option value="discover">TMDB discover</option><option value="subject">TMDB subject</option><option value="catalog">Stremio catalog</option><option value="trending">TMDB trending</option><option value="mdblist">MDBList list</option><option value="collection">TMDB collection</option><option value="items">Title ids</option></select>
<textarea id="srcVal" placeholder="movie:with_genres=878&sort_by=popularity.desc">movie:with_genres=878&sort_by=popularity.desc</textarea>
<div class="hint" id="srcHint"></div></section>
<section><h2>Text</h2><label>Title</label><input data-k="title" value="Sci-Fi"><label>Subtitle</label><input data-k="sub" value="">
<div class="row"><div><label>Font</label><select data-k="font"><option value="">inter</option><option>manrope</option><option>montserrat</option><option>bebas</option><option>barlow</option><option>exo</option><option>fira</option><option>serif</option></select></div>
<div><label>Case</label><select data-k="case"><option value="">as typed</option><option>upper</option><option>title</option></select></div></div>
<div class="row"><div><label>Text colour</label><input type="color" value="#ffffff" data-k="text_color"></div><div><label>Align</label><select data-k="align"><option value="">left</option><option>center</option></select></div></div>
<label>Text size <span id="v-text_size">auto</span></label><input type="range" min="0" max="40" value="0" data-k="text_size" data-scale=".01"></section>
<section><h2>Logo</h2><label>Logo image URL</label><input data-k="logo" placeholder="https://… (or a subject gives one)">
<div class="row"><div><label>Mode</label><select data-k="logo_mode"><option value="">white</option><option value="color">original colours</option></select></div>
<div><label>Scale <span id="v-logo_scale">1</span></label><input type="range" min="30" max="200" value="100" data-k="logo_scale" data-scale=".01"></div></div></section>
<section><h2>Background</h2><div class="row"><div><label>Colour <input type="checkbox" id="useColor"></label><input type="color" value="#3e6ca8" data-k="color"></div>
<div><label>Second colour <input type="checkbox" id="useColor2"></label><input type="color" value="#101420" data-k="bg_color2"></div></div>
<label>Lighting</label><div class="seg" data-k="lighting"><button data-v="" class="on">Classic</button><button data-v="glow">Glow</button><button data-v="plain">Plain</button></div>
<div class="row"><div><label>Vignette <span id="v-vignette">auto</span></label><input type="range" min="-1" max="100" value="-1" data-k="vignette" data-scale=".01"></div>
<div><label>Shade <span id="v-shade">auto</span></label><input type="range" min="-1" max="100" value="-1" data-k="shade" data-scale=".01"></div></div>
<label>Background image URL</label><input data-k="bg_img" placeholder="optional"></section>
<section><h2>Other</h2><div class="row"><div><label>Country (country style)</label><input data-k="country" placeholder="IN"></div><div><label>Seed</label><input data-k="seed" placeholder="daily"></div></div></section>
</div>
<div id="t-art" class="hide">
<section><h2>Preset</h2><select id="aPreset"></select><div class="hint">Operator presets (Admin › Presets). Short URL: /p/&lt;preset&gt;/&lt;type&gt;/&lt;id&gt;.jpg</div></section>
<section><h2>Variant</h2><div class="seg" id="aShape"><button data-v="poster" class="on">Poster</button><button data-v="landscape">Landscape</button><button data-v="thumbnail">Episode</button><button data-v="background">Background</button><button data-v="logo">Logo</button></div></section>
<section><h2>Title</h2><div class="row"><div><label>Type</label><select id="aType"><option>movie</option><option>series</option><option>anime</option></select></div><div><label>Id</label><input id="aId" value="tt0903747"></div></div>
<div class="row"><div><label>Season</label><input id="aS" value="1"></div><div><label>Episode</label><input id="aE" value="1"></div></div>
<label><input type="checkbox" id="aLogo"> logo on background</label></section>
<section><h2>For AIOMetadata</h2><div class="hint" id="aPatterns"></div></section>
</div>
<div id="t-manifest" class="hide"><section><h2>Manifest</h2><input id="mUrl" placeholder="https://…/manifest.json"><div style="margin-top:8px"><button class="btn" id="mGo">List catalogs</button></div>
<div class="hint">Uses the Folder covers settings for every catalog.</div></section><section id="mList"></section></div>
</aside>
<div class="stage"><div class="frame" id="frame"><img id="prev" alt=""></div>
<div class="url"><input id="url" readonly><button class="btn" id="copy">Copy URL</button></div><div class="err" id="err"></div></div>
</main>
<script>
const KEY=__KEY__, PRESETS=__PRESETS__, ORIGIN=location.origin;
const st={shape:"landscape",look:"",carousel:"right",tile:"",lighting:""};let tab="cover",aShape="poster",t=null;
const hints={discover:"movie:|tv: then TMDB discover params joined by &",subject:"person:Nolan · network:213 · company:A24 · keyword:time travel · genre:tv:18 · collection:1241",
catalog:"<manifest url>|<type>|<catalog id>[|genre=Action]",trending:"movie or tv",mdblist:"list id, e.g. 87667",collection:"TMDB collection id",items:"tt0111161,tmdb:movie:603"};
const $=s=>document.querySelector(s),$$=s=>[...document.querySelectorAll(s)];
$("#srcKind").onchange=()=>{$("#srcHint").textContent=hints[$("#srcKind").value];go()};$("#srcHint").textContent=hints.discover;
$$(".seg[data-k]").forEach(g=>g.querySelectorAll("button").forEach(b=>b.onclick=()=>{g.querySelectorAll("button").forEach(x=>x.classList.remove("on"));b.classList.add("on");st[g.dataset.k]=b.dataset.v;go()}));
$$("[data-k]:not(.seg)").forEach(el=>el.addEventListener("input",()=>{const sp=$("#v-"+el.dataset.k);if(sp)sp.textContent=val(el)??"auto";go()}));
["#useColor","#useColor2","#aLogo"].forEach(s=>$(s).onchange=go);["#aType","#aId","#aS","#aE","#aPreset"].forEach(s=>$(s).addEventListener("input",go));
$$("#aShape button").forEach(b=>b.onclick=()=>{$$("#aShape button").forEach(x=>x.classList.remove("on"));b.classList.add("on");aShape=b.dataset.v;go()});
$$(".tab").forEach(b=>b.onclick=()=>{$$(".tab").forEach(x=>x.classList.remove("on"));b.classList.add("on");tab=b.dataset.tab;["cover","art","manifest"].forEach(k=>$("#t-"+k).classList.toggle("hide",k!==tab));go()});
PRESETS.forEach(p=>{const o=document.createElement("option");o.value=p.slug;o.textContent=p.name+"  ("+p.id+")";$("#aPreset").appendChild(o)});
function val(el){if(el.type==="range"){const n=+el.value;if(n<0||(n===0&&el.dataset.k!=="angle"))return null;return el.dataset.scale?+(n*el.dataset.scale).toFixed(2):n}
 if(el.type==="color"){if(el.dataset.k==="color"&&!$("#useColor").checked)return null;if(el.dataset.k==="bg_color2"&&!$("#useColor2").checked)return null;if(el.dataset.k==="text_color"&&el.value==="#ffffff")return null}
 return el.value||null}
function coverParams(){const p=new URLSearchParams();for(const[k,v]of Object.entries(st))if(v)p.set(k,v);
 $$("#t-cover [data-k]:not(.seg)").forEach(el=>{const v=val(el);if(v!==null&&v!=="")p.set(el.dataset.k,v)});
 const sv=$("#srcVal").value.trim();if(sv)p.set($("#srcKind").value,sv);return p}
function coverURL(withKey){const p=coverParams();if(withKey)p.set("access_key",KEY);return ORIGIN+"/cover?"+p.toString()}
function artURL(){const ext=aShape==="logo"?"png":"jpg";const p=new URLSearchParams();if(aShape!=="poster")p.set("shape",aShape);
 if(aShape==="thumbnail"){p.set("season",$("#aS").value||1);p.set("episode",$("#aE").value||1)}if(aShape==="background"&&$("#aLogo").checked)p.set("logo","1");
 const q=p.toString();return `${ORIGIN}/p/${$("#aPreset").value||"hoard"}/${$("#aType").value}/${encodeURIComponent($("#aId").value.trim())}.${ext}`+(q?"?"+q:"")}
function patterns(){const s=$("#aPreset").value||"hoard",b=`${ORIGIN}/p/${s}/{type}/{id}.jpg`;
 $("#aPatterns").innerHTML=["Poster: "+b+"?shape={shape}","Landscape: "+b+"?shape=landscape","Background: "+b+"?shape=background","Logo: "+`${ORIGIN}/p/${s}/{type}/{id}.png?shape=logo`,"Episode thumbnail: "+b+"?shape=thumbnail&season={season}&episode={episode}"].map(x=>"<div style='margin:4px 0;word-break:break-all'>"+x+"</div>").join("")}
function go(){clearTimeout(t);t=setTimeout(render,350)}
function render(){if(tab==="manifest")return;const u=tab==="cover"?coverURL(true):artURL();const shown=tab==="cover"?coverURL(false)+"&access_key=…":u;
 $("#url").value=shown;$("#url").dataset.full=u;$("#err").textContent="";$("#frame").classList.add("busy");if(tab==="art")patterns();
 const img=new Image();img.onload=()=>{$("#prev").src=img.src;$("#frame").classList.remove("busy")};
 img.onerror=async()=>{$("#frame").classList.remove("busy");try{const r=await fetch(u);$("#err").textContent=r.status+" "+(await r.text()).slice(0,200)}catch(e){$("#err").textContent="request failed"}};img.src=u}
$("#copy").onclick=()=>{navigator.clipboard.writeText($("#url").dataset.full||$("#url").value);$("#copy").textContent="Copied";setTimeout(()=>$("#copy").textContent="Copy URL",1200)};
$("#mGo").onclick=async()=>{const p=coverParams();["title","catalog","discover","subject","trending","mdblist","collection","items"].forEach(k=>p.delete(k));p.set("url",$("#mUrl").value.trim());p.set("access_key",KEY);
 $("#mList").innerHTML="<div class='hint'>Loading…</div>";try{const d=await(await fetch("/cover/manifest?"+p)).json();
 $("#mList").innerHTML="<h2>"+(d.manifest||"")+" · "+d.count+" catalogs</h2>"+d.catalogs.map((c,i)=>`<div style="margin:10px 0"><div class="hint">${c.name} (${c.type})</div><img loading="lazy" src="${c.cover}" style="width:100%;border-radius:8px;background:#000"></div>`).join("")}catch(e){$("#mList").innerHTML="<div class='err'>Could not read that manifest</div>"}};
render();
</script></body></html>"""


@router.get("/cover/studio", response_class=HTMLResponse)
async def studio():
    import re
    import main as _m
    import presets as _p
    items = _p.public_list()
    pres = [{"id": p["id"], "name": p["name"], "slug": re.sub(r"[^a-z0-9]+", "-", p["name"].lower()).strip("-")} for p in items]
    html = _PAGE.replace("__KEY__", json.dumps(_m._cfg.ACCESS_KEY or "")).replace("__PRESETS__", json.dumps(pres))
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})
