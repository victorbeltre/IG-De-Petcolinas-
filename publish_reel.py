"""Publica un Reel en Instagram (Graph API).
Lee reel_publish.json -> {"reel_dir": "manchas-lagrimas"}; usa reels/<dir>/reel.mp4 y caption.txt.
El video se sirve desde raw.githubusercontent.com (repo publico)."""
import json, os, sys, time, requests
GRAPH = "https://graph.facebook.com/v19.0"
token = os.environ["IG_ACCESS_TOKEN"]; acc = os.environ["INSTAGRAM_ACCOUNT_ID"]
repo = os.environ["REPO"]; branch = os.environ.get("BRANCH", "main")
d = json.load(open("reel_publish.json"))["reel_dir"]
video_url = f"https://raw.githubusercontent.com/{repo}/{branch}/reels/{d}/reel.mp4"
caption = open(f"reels/{d}/caption.txt", encoding="utf-8").read().strip()
print("Video:", video_url)
r = requests.post(f"{GRAPH}/{acc}/media", data={"media_type": "REELS", "video_url": video_url, "caption": caption,
                  "share_to_feed": "true", "thumb_offset": "0", "access_token": token}, timeout=120)
print(r.status_code, r.text[:500]); r.raise_for_status(); cid = r.json()["id"]
for i in range(60):
    s = requests.get(f"{GRAPH}/{cid}", params={"fields": "status_code,status", "access_token": token}, timeout=60).json()
    print("estado:", s)
    if s.get("status_code") == "FINISHED": break
    if s.get("status_code") == "ERROR": sys.exit("Instagram rechazo el video: " + json.dumps(s))
    time.sleep(10)
else:
    sys.exit("El video no termino de procesarse a tiempo")
p = requests.post(f"{GRAPH}/{acc}/media_publish", data={"creation_id": cid, "access_token": token}, timeout=120)
print(p.status_code, p.text[:500]); p.raise_for_status()
mid = p.json()["id"]
link = requests.get(f"{GRAPH}/{mid}", params={"fields": "permalink", "access_token": token}, timeout=60).json()
print("PUBLICADO:", mid, link.get("permalink"))
