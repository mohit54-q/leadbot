"""AI Lead Gen + WhatsApp qualification bot (FastAPI + SQLite + Ollama)."""
import csv, hashlib, hmac, json, os, re, sqlite3
from contextlib import closing
import requests
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

DB = os.getenv("DB_PATH", "leads.db")
API_KEY = os.getenv("API_KEY", "change-me")
WA_TOKEN, WA_PHONE_ID = os.getenv("WA_TOKEN"), os.getenv("WA_PHONE_ID")  # empty = demo mode
VERIFY_TOKEN, APP_SECRET = os.getenv("VERIFY_TOKEN", "verify-me"), os.getenv("APP_SECRET")
CITIES = os.getenv("CITIES", "Ludhiana,Chandigarh,Patiala,Jaipur,Indore").split(",")
MODEL = os.getenv("OLLAMA_MODEL", "llama3.2:3b")
app = FastAPI(title="LeadBot")
BUSINESS_INFO = os.getenv("BUSINESS_INFO", "We build websites, chatbots and business automation for small businesses in India.")
HISTORY = {}  # last few messages per chat, kept in memory


def q(sql, args=()):
    with closing(sqlite3.connect(DB)) as con, con:
        con.row_factory = sqlite3.Row
        return con.execute(sql, args).fetchall()


q("""CREATE TABLE IF NOT EXISTS leads(phone TEXT PRIMARY KEY, name TEXT, city TEXT,
     category TEXT, stage TEXT DEFAULT 'new', opted_in INTEGER DEFAULT 0,
     need TEXT, budget TEXT, timeline TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP)""")


def auth(key):
    if key != API_KEY:
        raise HTTPException(401, "bad API key")


def clean_phone(raw):
    d = re.sub(r"\D", "", (raw or "").split(";")[0]).lstrip("0")
    if len(d) == 10:
        d = "91" + d
    return d if re.fullmatch(r"91[6-9]\d{9}", d) else None  # Indian mobiles only


@app.post("/generate")
def generate(limit: int = 300, x_api_key: str = Header("")):
    """Collect public business listings from OpenStreetMap (free, no key)."""
    auth(x_api_key)
    added, errors = 0, []
    for city in CITIES:
        query = f'''[out:json][timeout:60];area["name"="{city.strip()}"]["boundary"="administrative"]->.a;
        (nwr(area.a)["phone"]["name"];nwr(area.a)["contact:phone"]["name"];
         nwr(area.a)["contact:mobile"]["name"];);out tags 1000;'''
        try:
            r = requests.post("https://overpass-api.de/api/interpreter", data={"data": query},
                              headers={"User-Agent": "leadbot-portfolio/1.0"}, timeout=90)
            r.raise_for_status()
            items = r.json()["elements"]
        except (requests.RequestException, ValueError, KeyError) as e:
            errors.append(f"{city}: {e}")
            continue
        for item in items:
            t = item.get("tags", {})
            phone = next(filter(None, (clean_phone(t.get(k)) for k in
                         ("contact:mobile", "phone", "contact:phone"))), None)
            if not phone or q("SELECT 1 FROM leads WHERE phone=?", (phone,)):
                continue
            q("INSERT INTO leads(phone,name,city,category) VALUES(?,?,?,?)",
              (phone, t.get("name"), city.strip(), t.get("shop") or t.get("amenity") or t.get("office")))
            added += 1
            if added >= limit:
                break
        if added >= limit:
            break
    export()
    return {"added": added, "errors": errors}


def export():
    rows = q("SELECT * FROM leads ORDER BY created DESC")
    if rows:
        with open("leads.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(rows[0].keys())
            # neutralise spreadsheet formulas coming from public data
            w.writerows([["'" + v if isinstance(v, str) and v[:1] in "=+-@" else v for v in r] for r in rows])


def send(phone, text=None, template=None):
    if not (WA_TOKEN and WA_PHONE_ID):
        print(f"[DEMO -> {phone}] {text or template}")
        return True
    body = {"messaging_product": "whatsapp", "to": phone}
    if template:
        body |= {"type": "template", "template": {"name": template, "language": {"code": "en_US"}}}
    else:
        body |= {"type": "text", "text": {"body": text}}
    r = requests.post(f"https://graph.facebook.com/{os.getenv('GRAPH_VERSION', 'v23.0')}/{WA_PHONE_ID}/messages",
                      json=body, headers={"Authorization": f"Bearer {WA_TOKEN}"}, timeout=30)
    if not r.ok:
        print("WhatsApp error:", r.text)
    return r.ok


@app.post("/outreach")
def outreach(limit: int = 50, x_api_key: str = Header("")):
    """Only leads who gave consent (opted_in=1) get a business-initiated message."""
    auth(x_api_key)
    sent = 0
    for r in q("SELECT phone FROM leads WHERE opted_in=1 AND stage='new' LIMIT ?", (limit,)):
        if send(r["phone"], template=os.getenv("WA_TEMPLATE", "hello_world")):
            q("UPDATE leads SET stage='contacted' WHERE phone=?", (r["phone"],))
            sent += 1
    return {"sent": sent}


@app.post("/optin/{phone}")
def optin(phone: str, x_api_key: str = Header("")):
    auth(x_api_key)
    p = clean_phone(phone)
    if not p:
        raise HTTPException(400, "invalid number")
    q("INSERT INTO leads(phone,opted_in) VALUES(?,1) ON CONFLICT(phone) DO UPDATE SET opted_in=1", (p,))
    return {"phone": p, "opted_in": True}


def intent(text):
    """yes / no / unclear. Keywords first, local LLM for the rest."""
    t = re.sub(r"[^\w ]", "", text.lower()).strip()
    words = set(t.split())
    if words & {"no", "n", "nahi", "nahin", "nhi", "not"}:
        return "no"
    if words & {"yes", "y", "haan", "han", "ha", "ji", "ok", "interested", "chahiye", "chayie"}:
        return "yes"
    try:
        r = requests.post("http://127.0.0.1:11434/api/generate", timeout=60, json={
            "model": MODEL, "stream": False,
            "prompt": "Is this customer interested in our service? The message may be Hinglish. "
                      f"Answer with one word: yes, no or unclear.\nMessage: {text}"})
        ans = re.sub(r"[^a-z]", "", r.json()["response"].lower())
        return ans if ans in ("yes", "no") else "unclear"
    except (requests.RequestException, ValueError, KeyError):
        return "unclear"


def ai(phone, text):
    """Gemini runs the whole conversation. Returns (data, error)."""
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        return None, "key missing"
    lead = q("SELECT need,budget,timeline FROM leads WHERE phone=?", (phone,))[0]
    system = (
        "You are a friendly, natural sales assistant chatting for a business. You are an AI; say so if asked. "
        f"Business facts: {BUSINESS_INFO}\n"
        "Reply in the customer's language and tone (Hinglish if they use it). Respond to what they actually said, "
        "including small talk and questions, in 1-3 short sentences. Then, only when natural, move one step forward: "
        "understand their need, then budget, then timeline, then offer a call. Never repeat a question already answered. "
        "Never invent prices or promises; say the team will confirm. Do not pressure; accept a no politely.\n"
        f"Known so far: {json.dumps(dict(lead))}\n"
        'Return only JSON: {"reply": str, "need": str, "budget": str, "timeline": str, '
        '"status": "chatting" | "not_interested" | "call_requested"}. Use "" for unknown fields.')
    past = HISTORY.setdefault(phone, [])
    turn = {"role": "user", "parts": [{"text": text[:500]}]}
    error = "no model"
    for model in (os.getenv("GEMINI_MODEL", "gemini-3.8-flash"), "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
        try:
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                              headers={"x-goog-api-key": key}, timeout=30,
                              json={"systemInstruction": {"parts": [{"text": system}]},
                                    "contents": past + [turn],
                                    "generationConfig": {"responseMimeType": "application/json"}})
            if not r.ok:
                error = str(r.status_code)
                print("AI error:", model, r.status_code, r.text[:300], flush=True)
                continue
            out = json.loads(r.json()["candidates"][0]["content"]["parts"][-1]["text"])
            answer = str(out["reply"])
            past += [turn, {"role": "model", "parts": [{"text": answer}]}]
            del past[:-12]
            return out, None
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as e:
            error = type(e).__name__
            print("AI error:", model, e, flush=True)
    return None, error


def reply(phone, text):
    q("INSERT OR IGNORE INTO leads(phone) VALUES(?)", (phone,))
    stage = q("SELECT stage FROM leads WHERE phone=?", (phone,))[0]["stage"]
    low = text.strip().lower()
    if low in ("stop", "unsubscribe") or (stage == "opted_out" and low != "start"):
        return flow(phone, text)
    out, error = ai(phone, text)
    if not out:
        answer = flow(phone, text)
        if phone.startswith("web-"):  # show the reason in the demo only
            answer = f"[AI off: {error}] {answer}"
        return answer
    for field in ("need", "budget", "timeline"):
        if out.get(field):
            q(f"UPDATE leads SET {field}=? WHERE phone=?", (str(out[field])[:300], phone))
    lead = q("SELECT need,budget,timeline FROM leads WHERE phone=?", (phone,))[0]
    status = out.get("status")
    if status not in ("not_interested", "call_requested"):
        status = next((f"ask_{f}" for f in ("need", "budget", "timeline") if not lead[f]), "qualified")
    q("UPDATE leads SET stage=?, opted_in=1 WHERE phone=?", (status, phone))
    return str(out["reply"])


def flow(phone, text):
    """Conversation state machine: interest -> need -> budget -> timeline -> qualified."""
    q("INSERT OR IGNORE INTO leads(phone) VALUES(?)", (phone,))
    stage = q("SELECT stage FROM leads WHERE phone=?", (phone,))[0]["stage"]
    low = text.strip().lower()

    def move(new, msg, **fields):
        fields["stage"] = new
        cols = ",".join(f"{k}=?" for k in fields)  # keys come from this code only
        q(f"UPDATE leads SET {cols} WHERE phone=?", (*fields.values(), phone))
        return msg

    if low in ("stop", "unsubscribe"):
        return move("opted_out", "Theek hai, ab message nahi aayega.", opted_in=0)
    if stage == "opted_out" and low != "start":
        return None
    if low in ("call", "call me"):
        return move("call_requested", "Theek hai, hamari team aapko call karegi.")
    if stage in ("new", "contacted", "opted_out", "not_interested"):
        if stage == "not_interested" and low != "start":
            return None
        return move("ask_interest", "Namaste! Main ek automated assistant hoon. Kya aapko apne business "
                    "ke liye website/automation chahiye? (haan/nahi, STOP se band)", opted_in=1)
    if stage == "ask_interest":
        a = intent(text)
        if a == "yes":
            return move("ask_need", "Badhiya! Aapko kis cheez mein help chahiye?")
        if a == "no":
            return move("not_interested", "Koi baat nahi, dhanyavaad!")
        return "Samajh nahi aaya. Interested hain? haan ya nahi likhiye."
    if stage == "ask_need":
        return move("ask_budget", "Aapka approx budget kitna hai?", need=text)
    if stage == "ask_budget":
        return move("ask_timeline", "Kab tak chahiye?", budget=text)
    if stage == "ask_timeline":
        return move("qualified", "Shukriya! Details mil gayi. Team jaldi contact karegi. "
                    "Call chahiye to CALL likhiye.", timeline=text)
    return "Aapki details hamare paas hain. Call ke liye CALL likhiye."


@app.get("/webhook")
def verify(request: Request):
    p = request.query_params
    if p.get("hub.verify_token") == VERIFY_TOKEN:
        return PlainTextResponse(p.get("hub.challenge", ""))
    raise HTTPException(403)


@app.post("/webhook")
async def webhook(request: Request):
    raw = await request.body()
    if WA_TOKEN:  # live mode: accept only requests signed by Meta
        sig = "sha256=" + hmac.new((APP_SECRET or "").encode(), raw, hashlib.sha256).hexdigest()
        if not APP_SECRET or not hmac.compare_digest(sig.encode(), request.headers.get("x-hub-signature-256", "").encode()):
            raise HTTPException(403)
    for entry in json.loads(raw).get("entry", []):
        for change in entry.get("changes", []):
            for m in change.get("value", {}).get("messages", []):
                if m.get("type") == "text":
                    answer = reply(m["from"], m["text"]["body"])
                    if answer:
                        send(m["from"], answer)
    return {"ok": True}


@app.get("/stats")
def stats(x_api_key: str = Header("")):
    auth(x_api_key)
    export()
    return {r["stage"]: r["n"] for r in q("SELECT stage, COUNT(*) n FROM leads GROUP BY stage")}


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>LeadBot demo</title>
<style>
*{box-sizing:border-box;margin:0}
body{font:15px/1.45 "Segoe UI",system-ui,sans-serif;background:#0f3d3a;color:#fff;min-height:100vh;display:flex;flex-wrap:wrap;gap:48px;align-items:center;justify-content:center;padding:24px}
.info{max-width:340px}h1{font-size:34px;line-height:1.15;margin-bottom:12px}.info p{color:#bfe0d8}
ol{list-style:none;padding:0;margin-top:24px}li{padding:9px 14px;border-left:3px solid #2d6660;color:#9cc5bc}
li.on{border-color:#ffd166;color:#fff;font-weight:600}
.phone{width:380px;max-width:100%;height:640px;max-height:88vh;display:flex;flex-direction:column;border-radius:22px;overflow:hidden;background:#efe7dd;box-shadow:0 24px 60px #0007}
header{background:#075e54;padding:14px 16px;display:flex;justify-content:space-between;align-items:center}
header b{display:block}header small{color:#cfe9e2}
button{font:inherit;cursor:pointer;border:0;border-radius:20px;padding:8px 14px}
#log{flex:1;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:8px;color:#111}
.m{max-width:80%;padding:8px 12px;border-radius:10px;background:#fff;white-space:pre-wrap;overflow-wrap:anywhere}
.me{align-self:flex-end;background:#dcf8c6}.bot{align-self:flex-start}
#quick{display:flex;gap:8px;padding:0 12px 8px;flex-wrap:wrap}#quick button{background:#fff;color:#075e54}
.bar{display:flex;gap:8px;padding:10px;background:#f0f0f0}
input{flex:1;min-width:0;border:0;border-radius:20px;padding:10px 14px;font:inherit}
.bar button{background:#00a884;color:#fff}
</style></head><body>
<section class="info"><h1>Lead qualification bot</h1>
<p>Chat like a customer. The bot collects need, budget and timeline, then marks the lead as qualified. This is a web demo, not WhatsApp.</p>
<ol><li data-s="ask_interest">Interest</li><li data-s="ask_need">Need</li><li data-s="ask_budget">Budget</li><li data-s="ask_timeline">Timeline</li><li data-s="qualified">Qualified</li><li data-s="call_requested">Call requested</li></ol></section>
<main class="phone"><header><div><b>LeadBot</b><small>Automated assistant</small></div><button id="reset">New chat</button></header>
<div id="log" aria-live="polite"></div><div id="quick"></div>
<div class="bar"><input id="text" maxlength="500" placeholder="Type a message" aria-label="Message"><button id="send">Send</button></div></main>
<script>
const $=id=>document.getElementById(id);let sid;
const chips={"":["hi","aap kya karte ho?"]};
function bubble(t,c){const d=document.createElement("div");d.className="m "+c;d.textContent=t;$("log").append(d);$("log").scrollTop=1e9}
function show(stage){document.querySelectorAll("li").forEach(l=>l.classList.toggle("on",l.dataset.s===stage));
$("quick").replaceChildren(...(chips[stage]||[]).map(t=>{const b=document.createElement("button");b.textContent=t;b.onclick=()=>send(t);return b}))}
async function send(t){t=t.trim();if(!t)return;bubble(t,"me");$("text").value="";
try{const r=await fetch("/chat",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({session:sid,text:t})});
if(!r.ok)throw 0;const d=await r.json();bubble(d.reply,"bot");show(d.stage)}catch(e){bubble("Message not delivered. Wait a minute and send it again.","bot")}}
function reset(){sid=Math.random().toString(36).slice(2,12);$("log").replaceChildren();bubble("Kuch bhi poochiye.","bot");show("")}
$("send").onclick=()=>send($("text").value);$("text").onkeydown=e=>{if(e.key==="Enter")send($("text").value)};$("reset").onclick=reset;reset();
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
def home():
    return PAGE


@app.post("/chat")
async def chat(request: Request):
    """Web demo chat. 'web-' ids can never touch a real phone lead."""
    try:
        data = await request.json()
        sid, text = str(data["session"]), str(data["text"])[:500]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "bad request")
    if not re.fullmatch(r"[a-z0-9]{4,20}", sid):
        raise HTTPException(400, "bad session")
    phone = "web-" + sid
    answer = reply(phone, text) or "Chat band hai. Dobara shuru karne ke liye start likhiye."
    stage = q("SELECT stage FROM leads WHERE phone=?", (phone,))[0]["stage"]
    return {"reply": answer, "stage": stage}


if __name__ == "__main__":  # terminal chat demo, no WhatsApp needed
    print("Type a message (exit to quit)")
    while (msg := input("You: ")) != "exit":
        print("Bot:", reply("919999999999", msg))
