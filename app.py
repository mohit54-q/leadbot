"""AI Lead Gen + WhatsApp qualification bot (FastAPI + SQLite + Ollama)."""
import csv, hashlib, hmac, json, os, re, sqlite3
from contextlib import closing
import requests
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse

DB = os.getenv("DB_PATH", "leads.db")
API_KEY = os.getenv("API_KEY", "change-me")
WA_TOKEN, WA_PHONE_ID = os.getenv("WA_TOKEN"), os.getenv("WA_PHONE_ID")  # empty = demo mode
VERIFY_TOKEN, APP_SECRET = os.getenv("VERIFY_TOKEN", "verify-me"), os.getenv("APP_SECRET")
CITIES = os.getenv("CITIES", "Ludhiana,Chandigarh,Patiala,Jaipur,Indore").split(",")
MODEL = os.getenv("OLLAMA_MODEL", "llama3.2:3b")
app = FastAPI(title="LeadBot")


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


def reply(phone, text):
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


if __name__ == "__main__":  # terminal chat demo, no WhatsApp needed
    print("Type a message (exit to quit)")
    while (msg := input("You: ")) != "exit":
        print("Bot:", reply("919999999999", msg))