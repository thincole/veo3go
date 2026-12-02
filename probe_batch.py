"""Do tran song song thuc te cua server Veo3 bang MOT message batch.

Cau hoi can tra loi: server chay toi da bao nhieu job CUNG LUC cho mot license?
- Gui N item trong MOT message (dung giao thuc batch co san cua server).
- Dem so task o trang thai video_processing cung mot thoi diem.

Cach chay:
    python probe_batch.py --count 6
    python probe_batch.py --count 10 --image duongdan.jpg

Khong truyen --image thi lay 1 anh that tu Shopee DB (claim 1 SP roi tra lai ngay).
TON prompt: moi item la 1 prompt trong 199 cua phien.
"""

import argparse
import asyncio
import base64
import json
import os
import sys
import time
import uuid

import websockets

APP_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, APP_DIR)

DEFAULT_WSS = "wss://ws.nhungoc.me/"
ACCOUNTS_FILE = os.path.join(APP_DIR, "veo3_accounts.json")

PROCESS_EVENTS = ("video_processing", "progress", "job_processing", "video_upscaling")
DONE_EVENTS = ("video_result", "job_result", "error", "job_error")


def load_acc():
    with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
        accs = json.load(f)
    for a in accs:
        if a.get("api_key"):
            return a
    sys.exit("Khong co license trong veo3_accounts.json")


def grab_image_from_shopee():
    """Claim 1 san pham, tai anh ve, tra san pham lai DB. Tra ve duong dan anh."""
    from shopee_db_helper import ShopeeDatabaseClient, load_settings

    st = load_settings()
    client = ShopeeDatabaseClient(
        server_url=st.get("sv_server_url"),
        api_key=st.get("sv_api_key"),
    )
    client_id = st.get("sv_client_id", "probe")
    print("  Dang claim 1 san pham de lay anh...")
    prods = client.claim_jobs(
        market=st.get("seedvis_market", "VN"),
        client_id=client_id,
        limit=1,
        sort_by=st.get("seedvis_sort_by", "sold"),
        min_item_id=st.get("seedvis_min_item_id", 0),
        min_commission=st.get("seedvis_min_commission", 0),
        min_sold=st.get("seedvis_min_sold", 0),
        min_price=st.get("seedvis_min_price", 0),
        max_price=st.get("seedvis_max_price") or None,
    )
    if not prods:
        sys.exit("  DB khong tra san pham nao. Truyen --image de tu chi dinh anh.")
    p = prods[0]
    iid = p.get("item_id")
    url = p.get("image_url")
    if not url:
        sys.exit("  San pham khong co image_url")

    out_dir = os.path.join(APP_DIR, "downloads", "probe")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"probe_{iid}.jpg")
    ok = ShopeeDatabaseClient.download_image(url, path)
    # Tra san pham ve pending vi chi muon anh
    try:
        client.release_single_job(iid)
        print(f"  Da tra SP {iid} ve pending")
    except Exception:
        pass
    if not ok:
        sys.exit("  Tai anh that bai")
    print(f"  Anh: {path} ({os.path.getsize(path) // 1024} KB)")
    return path


def build_payload(image_path, count):
    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    items = []
    ids = []
    for i in range(count):
        tid = str(uuid.uuid4())
        ids.append(tid)
        items.append({
            "task_id": tid,
            "image_base64": b64,
            "mime_type": "image/jpeg",
            "prompt": f"Product commercial shot {i + 1}: two hands presenting the item on a clean tabletop, soft studio light.",
            "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
            "seed": 0,
            "upscale_1080p": False,
            "duration_seconds": 8,
            "allow_silent_video": True,
        })
    return {"event": "submit_image_video_batch", "data": items}, ids


async def run(count, image, wait_sec):
    acc = load_acc()
    if not image:
        image = grab_image_from_shopee()

    payload, ids = build_payload(image, count)
    print(f"\n  Mo phien + dang ky (1 phien duy nhat, cpu_id that)...")
    ws = await websockets.connect(DEFAULT_WSS, ping_interval=20, ping_timeout=40, max_size=104857600)
    await ws.send(json.dumps({"event": "register", "data": {"license_key": acc["api_key"], "cpu_id": acc["cpu_id"]}}))
    for i in (1, 2):
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
        if msg.get("event") == "registration_failed":
            err = msg.get("data", {})
            print(f"  Dang ky that bai: {err}")
            await ws.close()
            return

    print(f"  Dang ky xong. Gui {count} item trong MOT message.")
    t0 = time.monotonic()
    await ws.send(json.dumps(payload))

    by_task = {}
    timeline = []
    active = 0
    peak = 0
    end = t0 + wait_sec

    while time.monotonic() < end:
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=max(0.5, end - time.monotonic()))
        except asyncio.TimeoutError:
            break
        try:
            msg = json.loads(raw)
        except Exception:
            continue
        event = msg.get("event", "?")
        data = msg.get("data")

        entries = []
        if isinstance(data, dict):
            entries = [data]
            for r in data.get("batch_results", []) or []:
                entries.append(r)
        elif isinstance(data, list):
            entries = [d for d in data if isinstance(d, dict)]

        for d in entries:
            tid = d.get("task_id")
            if tid not in ids:
                continue
            idx = ids.index(tid) + 1
            rel = time.monotonic() - t0
            by_task.setdefault(tid, []).append((rel, event))
            timeline.append((rel, idx, event, d))
            if event in PROCESS_EVENTS:
                if not any(e in PROCESS_EVENTS for _, e in by_task[tid][:-1]):
                    active += 1
                    peak = max(peak, active)
            elif event in DONE_EVENTS:
                if active > 0:
                    active -= 1

    print(f"\n  TIMELINE ({len(timeline)} su kien)")
    for rel, idx, event, d in sorted(timeline)[:80]:
        extra = ""
        if d.get("queue_position") is not None:
            extra = f" queue=#{d['queue_position']}"
        if d.get("progress") is not None:
            extra += f" {d['progress']}%"
        if d.get("error"):
            extra += f" err={str(d['error'])[:60]}"
        print(f"   +{rel:6.1f}s  task#{idx:<3} {event}{extra}")

    print(f"\n  TOM TAT")
    print(f"   Item gui di          : {count}")
    print(f"   Task co phan hoi     : {len(by_task)}/{count}")
    print(f"   Dinh song song do duoc: {peak}")
    print(f"   Gioi han license khai : 5 (veo3_unlimited_threads)")
    if peak > 5:
        print("   => Server chay NHIEU HON 5 cung luc. Batch la duong vuot tran.")
    else:
        print("   => Server giu dung tran 5. Batch khong vuot duoc; can them license.")

    try:
        await ws.close()
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser(description="Do so job song song that te bang mot message batch")
    ap.add_argument("--count", type=int, default=6, help="so item trong 1 message (mac dinh 6)")
    ap.add_argument("--image", default="", help="duong dan anh jpg; bo trong = lay tu Shopee DB")
    ap.add_argument("--wait", type=int, default=180, help="so giay theo doi (mac dinh 180)")
    args = ap.parse_args()
    if args.count < 2:
        sys.exit("can --count >= 2")
    asyncio.run(run(args.count, args.image, args.wait))


if __name__ == "__main__":
    main()
