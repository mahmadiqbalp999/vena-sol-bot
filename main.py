import requests, time, os

TOKEN = os.environ.get("BOT_TOKEN")
URL = f"https://api.telegram.org/bot{TOKEN}"

def send(chat_id, text):
    requests.get(f"{URL}/sendMessage", params={"chat_id": chat_id, "text": text})

last_id = 0
print("Vena Sol Bot Chal Gaya...")

while True:
    try:
        r = requests.get(f"{URL}/getUpdates", params={"offset": last_id+1, "timeout": 10}).json()
        for u in r.get("result", []):
            last_id = u["update_id"]
            msg = u.get("message", {})
            chat_id = msg.get("chat", {}).get("id")
            text = msg.get("text", "")
            if text == "/start":
                send(chat_id, "Assalam-o-Alaikum M Ahmad! Vena Sol Bot Live Hai")
            elif text:
                send(chat_id, f"Tune likha: {text} - Bot kaam kar raha hai!")
    except:
        pass
    time.sleep(1)
