# AI Lead Generation and WhatsApp Qualification System
Python (FastAPI), n8n, SQLite, Ollama, WhatsApp Cloud API.

Flow: n8n (daily) -> OpenStreetMap leads -> SQLite/CSV -> consented outreach -> chatbot -> qualified / call requested.

## Setup
1. Install Python 3.10+, Node.js (version n8n asks for), Ollama.
2. `pip install -r requirements.txt` and `ollama pull llama3.2:3b`
3. Demo chat: `python app.py`
4. Server: `uvicorn app:app --port 8000`
5. In a second terminal: `npx n8n`, open http://localhost:5678, Import from File -> n8n_workflow.json, Execute, then Publish/Activate.
   (If n8n runs in Docker, replace 127.0.0.1 with host.docker.internal and start uvicorn with --host 0.0.0.0.)

## WhatsApp (free test number)
1. developers.facebook.com -> Create app -> add WhatsApp. Add your own/friends' numbers as test recipients.
2. Set env vars before starting uvicorn: WA_TOKEN, WA_PHONE_ID, APP_SECRET, VERIFY_TOKEN, API_KEY
   (change API_KEY in the n8n nodes too).
3. `cloudflared tunnel --url http://localhost:8000`; set webhook to https://<url>/webhook and subscribe to "messages".
4. Consent: `curl -X POST -H "x-api-key: KEY" http://localhost:8000/optin/98XXXXXXXX`

## Notes
- Lead count depends on OpenStreetMap coverage; add cities with the CITIES env var.
- Do not bulk-message scraped numbers. Outreach is limited to opted-in leads.
- Calling is a human follow-up (status call_requested).
- Lead data (c) OpenStreetMap contributors (ODbL).
