import os
import sys
import json
import urllib.request
import urllib.error
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import candidate
from dotenv import load_dotenv
import telegram_query_engine

load_dotenv(candidate.ENV)
token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

if not token or not chat_id:
    print("Missing token or chat_id")
    sys.exit(1)


def api_post(method, payload_dict, timeout=10, retries=2):
    url = f"https://api.telegram.org/bot{token}/{method}"
    payload = json.dumps(payload_dict).encode("utf-8")
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries:
                try:
                    body = json.loads(e.read().decode("utf-8"))
                    wait_s = int(body.get("parameters", {}).get("retry_after", 5)) + 1
                except Exception:
                    wait_s = 6
                wait_s = min(wait_s, 30)
                print(f"[Rate limit 429] {method} waiting {wait_s}s...", flush=True)
                time.sleep(wait_s)
                continue
            raise


def delete_msg(mid, cid=chat_id):
    try:
        url = f"https://api.telegram.org/bot{token}/deleteMessage"
        payload = json.dumps({"chat_id": cid, "message_id": mid}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=4) as resp:
            return json.loads(resp.read().decode("utf-8")).get("ok", False)
    except Exception:
        return False


# 1. Clear application messages and questions tracking
apps = telegram_query_engine.clear_all_application_messages()
qs = telegram_query_engine.clear_all_pending_questions()

# 2. Find latest message ID in chat via silent probe, then include probe in deletion set
probe = api_post("sendMessage", {"chat_id": chat_id, "text": ".", "disable_notification": True})
latest_mid = probe["result"]["message_id"]
print(f"Latest chat message ID: {latest_mid}", flush=True)

# 3. Collect target IDs to delete (leave ZERO clutter behind)
to_delete = set()
for mid, _ in apps:
    to_delete.add(mid)
for mid in qs:
    to_delete.add(mid)

pinned_file = candidate.DATA / "pinned_status.json"
if pinned_file.exists():
    try:
        old_mid = json.loads(pinned_file.read_text(encoding="utf-8")).get("message_id")
        if old_mid:
            to_delete.add(old_mid)
    except Exception:
        pass

for mid in range(latest_mid, max(1, latest_mid - 250), -1):
    to_delete.add(mid)

print(f"Clearing {len(to_delete)} message slots...", flush=True)
with ThreadPoolExecutor(max_workers=6) as pool:
    results = list(pool.map(delete_msg, to_delete))
    deleted_count = sum(1 for r in results if r)

print(f"Deleted {deleted_count} messages from chat.", flush=True)

# 4. Unpin any remaining pinned messages first (with 429 retry)
try:
    api_post("unpinAllChatMessages", {"chat_id": chat_id})
except Exception as e:
    print(f"[Warn] unpinAllChatMessages: {e}", flush=True)

# 5. Post the ONE main Live Control Panel and pin ONLY that message
import telegram_bot_service as TB
m = TB.get_realtime_metrics()
text = TB.format_status_message(header="📌 <b>Job Deck Live Control Panel (Pinned)</b>", metrics=m)
kb = TB.get_smart_keyboard(m).to_dict()

sent = api_post("sendMessage", {
    "chat_id": chat_id,
    "text": text,
    "reply_markup": kb,
    "parse_mode": "HTML",
    "disable_notification": True,
})
panel_mid = sent["result"]["message_id"]
api_post("pinChatMessage", {"chat_id": chat_id, "message_id": panel_mid, "disable_notification": True})

# Clean up the "Bot pinned a message" service message created right after pinning (panel_mid + 1)
time.sleep(0.3)
delete_msg(panel_mid + 1)

TB.save_pinned_status_info(int(chat_id), panel_mid)

# 6. Verify via getChat that strictly 1 panel is pinned
chat_info = api_post("getChat", {"chat_id": chat_id})
pinned_obj = chat_info.get("result", {}).get("pinned_message", {})
print(f"Verified active pinned panel ID: {pinned_obj.get('message_id')} (saved: {panel_mid})", flush=True)
