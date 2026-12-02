"""Que thử số phiên WebSocket trên MỘT license Veo3.

Mục đích: xác định server đang khoá 5 luồng song song theo KIỂU nào.
- Nếu khoá theo (license_key + cpu_id): mỗi cpu_id mới là một "thiết bị" riêng,
  mở N phiên với N cpu_id khác nhau sẽ có N bộ 5 slot.
- Nếu khoá theo license_key: phiên thứ hai sẽ bị đá bằng mã 4001
  ("replaced by reconnect") hoặc registration_failed.

Cách chạy:
    python probe_slots.py                       # chỉ đăng ký, KHÔNG tốn prompt
    python probe_slots.py --sessions 4
    python probe_slots.py --submit --image duongdan.jpg --sessions 3

--submit sẽ gửi 1 job thật cho mỗi phiên (TỐN prompt trong hạn mức 199/phiên).
Kết quả in ra: phiên nào sống, phiên nào bị đá, và mốc thời gian nhận
video_queued / video_processing của từng phiên để thấy chúng chạy song song hay xếp hàng.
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
DEFAULT_WSS = "wss://ws.nhungoc.me/"
ACCOUNTS_FILE = os.path.join(APP_DIR, "veo3_accounts.json")

# Toàn bộ mã lỗi được coi là "phiên bị từ chối" khi đăng ký
REJECT_HINTS = ("registration_failed", "4001", "reconnect", "license", "limit", "max")


def load_license():
    """Đọc license đầu tiên còn dùng được trong veo3_accounts.json."""
    if not os.path.exists(ACCOUNTS_FILE):
        sys.exit(f"Khong thay file: {ACCOUNTS_FILE}")
    with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
        accounts = json.load(f)
    for acc in accounts:
        if acc.get("api_key") and not acc.get("permanent_exhausted"):
            return acc
    for acc in accounts:
        if acc.get("api_key"):
            return acc
    sys.exit("Khong co license key nao trong veo3_accounts.json")


SAME_CPU = True


def cpu_variant(base_cpu, idx):
    """cpu_id cho phiên thứ idx.

    Mặc định dùng ĐÚNG cpu_id thật cho mọi phiên: server đã chứng minh nó verify
    license theo cpu_id (cpu_id bịa -> "License verification failed"). Cờ
    --fake-cpu để thử lại nhánh đó khi cần.
    """
    if FAKE_CPU:
        return f"{base_cpu}-probe{idx}"
    return base_cpu


async def watch_session(name, ws, out, stop_at):
    """Đọc mọi event của một phiên, ghi lại kèm mốc thời gian."""
    try:
        while time.monotonic() < stop_at:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(0.1, stop_at - time.monotonic()))
            except asyncio.TimeoutError:
                return
            try:
                msg = json.loads(raw)
            except Exception:
                out.append((name, "raw", str(raw)[:160]))
                continue
            event = msg.get("event", "?")
            data = msg.get("data")
            if isinstance(data, dict):
                tid = data.get("task_id")
                if tid:
                    # Rút gọn payload: chỉ giữ thứ cần để đọc timeline
                    keep = {k: v for k, v in data.items() if k in ("task_id", "queue_position", "progress", "error", "message", "code", "status")}
                else:
                    keep = {k: v for k, v in data.items() if k in ("queue_position", "progress", "error", "message", "code", "status")}
            else:
                keep = data
            out.append((name, event, keep))
    except websockets.ConnectionClosed as exc:
        out.append((name, "closed", f"code={exc.code} reason={exc.reason}"))
    except Exception as exc:
        out.append((name, "error", repr(exc)))


def find_threads(obj, depth=0):
    """Dò veo3_unlimited_threads ở bất kỳ độ sâu nào (data có thể là dict hoặc list)."""
    if depth > 5:
        return None
    if isinstance(obj, dict):
        if "veo3_unlimited_threads" in obj:
            return obj["veo3_unlimited_threads"]
        for v in obj.values():
            got = find_threads(v, depth + 1)
            if got is not None:
                return got
    elif isinstance(obj, list):
        for v in obj:
            got = find_threads(v, depth + 1)
            if got is not None:
                return got
    return None


def summarize_data(data):
    """Tóm tắt payload bất kể dict hay list."""
    if isinstance(data, dict):
        parts = []
        threads = find_threads(data)
        if threads is not None:
            parts.append(f"threads={threads}")
        for key in ("error", "message", "status", "reason"):
            if data.get(key):
                parts.append(f"{key}={data[key]}")
        return " ".join(parts)
    if isinstance(data, list):
        chunks = []
        for item in data[:3]:
            if isinstance(item, dict):
                threads = find_threads(item)
                if threads is not None:
                    chunks.append(f"threads={threads}")
                for key in ("error", "message", "status"):
                    if item.get(key):
                        chunks.append(f"{key}={item[key]}")
        return f"list[{len(data)}] " + " ".join(chunks)
    return str(data)[:120]


def verdict_of(msg):
    """Phân loại phản hồi đăng ký: ok / busy / reject.

    Chỉ dựa vào event và nội dung lỗi thật — KHÔNG quét cả payload, vì payload
    thành công vẫn có chữ 'license' (license_plan, license_key...) và sẽ bị
    nhận nhầm là từ chối.
    """
    event = msg.get("event", "")
    data = msg.get("data")
    err = ""
    if isinstance(data, dict):
        err = str(data.get("error") or data.get("message") or data.get("reason") or "")
    elif isinstance(data, list):
        err = json.dumps(data, ensure_ascii=False)
    low = err.lower()

    if event == "registration_failed":
        if "busy" in low:
            return "busy"
        return "reject"
    if event in ("error", "job_error") and ("verification failed" in low or "4001" in low):
        return "reject"
    return "ok"


async def register_one(idx, acc, out, log):
    """Mở 1 phiên và đăng ký. Trả về (ws, cpu_id, ok)."""
    name = f"S{idx}"
    cpu = cpu_variant(acc.get("cpu_id") or "cpu-probe", idx)

    for attempt in range(1, 4):
        try:
            ws = await websockets.connect(DEFAULT_WSS, ping_interval=20, ping_timeout=40, max_size=104857600)
        except Exception as exc:
            log.append(f"{name}: khong mo duoc ket noi ({exc!r})")
            return None, cpu, False

        try:
            await ws.send(json.dumps({"event": "register", "data": {"license_key": acc["api_key"], "cpu_id": cpu}}))
            # Server gửi 2 message: registered(pending) rồi registered(verified)
            outcome = "ok"
            for step in (1, 2):
                raw = await asyncio.wait_for(ws.recv(), timeout=20)
                msg = json.loads(raw)
                event = msg.get("event", "?")
                log.append(f"{name} [{idx}] lan{attempt} msg{step} event={event} {summarize_data(msg.get('data'))}")
                outcome = verdict_of(msg)
                if outcome != "ok":
                    break

            if outcome == "ok":
                return ws, cpu, True

            try:
                await ws.close()
            except Exception:
                pass

            if outcome == "busy" and attempt < 3:
                log.append(f"{name}: server busy, cho 6s roi thu lai ({attempt}/3)")
                await asyncio.sleep(6)
                continue

            log.append(f"{name}: bi tu choi ({outcome}) sau {attempt} lan")
            return None, cpu, False

        except asyncio.TimeoutError:
            log.append(f"{name}: khong nhan duoc phan hoi dang ky trong 20s")
        except Exception as exc:
            log.append(f"{name}: loi dang ky ({exc!r})")
        try:
            await ws.close()
        except Exception:
            pass
        return None, cpu, False

    return None, cpu, False


def build_submit(image_path, prompt, count=1):
    """Payload y hệt app gửi. count > 1 = gửi nhiều item trong MỘT message."""
    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    items = []
    task_ids = []
    for _ in range(max(1, count)):
        tid = str(uuid.uuid4())
        task_ids.append(tid)
        items.append({
            "task_id": tid,
            "image_base64": b64,
            "mime_type": "image/jpeg",
            "prompt": prompt,
            "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT",
            "seed": 0,
            "upscale_1080p": False,
            "duration_seconds": 8,
            "allow_silent_video": True,
        })
    return {"event": "submit_image_video_batch", "data": items}, task_ids


async def main_async(args):
    acc = load_license()
    log = []
    out = []

    print("=" * 68)
    print(f"  QUE THU SO PHIEN - {args.sessions} phien tren 1 license")
    print(f"  License : {str(acc.get('api_key'))[:10]}...   WSS: {DEFAULT_WSS}")
    print(f"  Che do  : {'GUI JOB THAT (ton prompt)' if args.submit else 'CHI DANG KY (khong ton prompt)'}")
    print("=" * 68)

    sessions = []
    for idx in range(1, args.sessions + 1):
        ws, cpu, ok = await register_one(idx, acc, out, log)
        for line in log:
            print("  " + line)
        log.clear()
        if ok:
            sessions.append((f"S{idx}", ws, cpu))
        await asyncio.sleep(1.0)

    print()
    print(f"  => {len(sessions)}/{args.sessions} phien dang ky thanh cong")
    if len(sessions) < args.sessions:
        print("  => Server KHONG cho mo nhieu phien tren cung license (hoac gioi han so thiet bi).")
        print("     Ket luan: phai mua them license de tang tong luong.")
    else:
        print("  => Server chap nhan nhieu phien tren cung license_key.")

    if not sessions:
        return

    # Lắng nghe song song để phát hiện phiên bị đá sau khi các phiên khác vào
    stop_at = time.monotonic() + args.watch
    watchers = [asyncio.create_task(watch_session(n, w, out, stop_at)) for n, w, _ in sessions]

    if args.submit:
        if not args.image or not os.path.exists(args.image):
            print("\n  --submit can --image hop le. Bo qua phan gui job.")
        else:
            prompt = args.prompt or "Product commercial shot, two hands presenting the item on a clean tabletop."
            if args.batch > 1:
                # Một message, N item: kiểm tra server đếm "message" hay đếm "job"
                name, ws, _ = sessions[0]
                payload, tids = build_submit(args.image, prompt, args.batch)
                print(f"\n  BATCH: gui {args.batch} item trong MOT message qua {name}, cho {args.wait}s")
                t0 = time.monotonic()
                try:
                    await ws.send(json.dumps(payload))
                except Exception as exc:
                    print(f"  {name}: gui that bai ({exc!r})")
                    tids = []
                await asyncio.sleep(args.wait)

                print("\n  TIMELINE THEO TASK")
                seq = {}
                for name_, event, data in out:
                    j = json.dumps(data, ensure_ascii=False)
                    hit = next((t for t in tids if t in j), None)
                    if not hit:
                        continue
                    n = seq.get(hit, 0) + 1
                    seq[hit] = n
                    print(f"    task#{tids.index(hit) + 1} +{time.monotonic() - t0:6.1f}s  {event}  {j[:110]}")
                print(f"\n  {len(seq)}/{len(tids)} task co phan hoi rieng.")
                print("   - Nhieu task cung 'video_processing' => server chay song song theo ITEM, batch la duong vuot.")
                print("   - Chi lan luot tung task            => gioi han nam o POOL server, batch khong giup.")
            else:
                print(f"\n  Gui 1 job/ phien (prompt: {prompt[:50]}...), cho toi da {args.wait}s")
                submit_at = {}
                for name, ws, _ in sessions:
                    try:
                        payload, _tids = build_submit(args.image, prompt, 1)
                        await ws.send(json.dumps(payload))
                        submit_at[name] = time.monotonic()
                    except Exception as exc:
                        print(f"  {name}: gui that bai ({exc!r})")
                await asyncio.sleep(args.wait)

                print("\n  TIMELINE (giay ke tu luc gui)")
                first_seen = {}
                for name, event, data in out:
                    if event in ("video_queued", "queued", "video_processing", "progress", "job_processing", "video_result", "job_result", "error", "job_error", "closed"):
                        t0 = submit_at.get(name)
                        rel = f"{time.monotonic() - t0:6.1f}" if t0 else "   ?  "
                        if name not in first_seen:
                            first_seen[name] = event
                        print(f"    {name} +{rel}s  {event}  {json.dumps(data, ensure_ascii=False)[:110]}")

                print("\n  DOC KET QUA:")
                print("   - Nhieu phien cung vao 'video_processing' gan nhu dong thoi => chay song song that,")
                print("     giu duoc nhieu phien thi ban da vuot tran 5.")
                print("   - Moi phien queued voi queue_position tang dan va chi mot phien processing")
                print("     => server chi chay 5 job cung luc, them phien chi lam hang doi dai hon.")

    await asyncio.gather(*watchers, return_exceptions=True)

    print("\n  SU KIEN SAU KHI DANG KY")
    leftovers = [(n, e, d) for (n, e, d) in out if e not in ("raw",)]
    if not leftovers:
        print("    (khong co su kien gi - cac phien im lang, khong bi da)")
    for name, event, data in leftovers[:60]:
        print(f"    {name}  {event}  {json.dumps(data, ensure_ascii=False)[:120]}")

    closed = {n for (n, e, _) in out if e == "closed"}
    if closed:
        print(f"\n  CANH BAO: phien bi dong: {', '.join(sorted(closed))} -> server da da phien trung.")
    else:
        print(f"\n  Khong phien nao bi dong trong {args.watch}s theo doi.")

    for _, ws, _ in sessions:
        try:
            await ws.close()
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser(description="Kiem tra server Veo3 co cho mo nhieu phien tren 1 license")
    ap.add_argument("--sessions", type=int, default=3, help="so phien mo cung luc (mac dinh 3)")
    ap.add_argument("--watch", type=int, default=25, help="so giay theo doi su kien (mac dinh 25)")
    ap.add_argument("--submit", action="store_true", help="gui 1 job that cho moi phien (TON prompt)")
    ap.add_argument("--batch", type=int, default=1, help="gui N item trong MOT message tren phien dau (TON N prompt)")
    ap.add_argument("--fake-cpu", action="store_true",
                    help="thu cpu_id bia (da biet ket qua: License verification failed)")
    ap.add_argument("--image", default="", help="duong dan anh jpg de gui khi --submit")
    ap.add_argument("--prompt", default="", help="prompt thay cho prompt mac dinh")
    ap.add_argument("--wait", type=int, default=90, help="so giay cho ket qua khi --submit (mac dinh 90)")
    args = ap.parse_args()

    if args.sessions < 2:
        sys.exit("Can --sessions >= 2 de so sanh")
    global FAKE_CPU
    FAKE_CPU = args.fake_cpu
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
