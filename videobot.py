"""Threads Video Bot: tạo video kiểu Threads (giọng đọc nam/nữ, nhạc YouTube, video nền) qua bot Telegram."""
import asyncio, hashlib, hmac, html, ipaddress, os, random, re, shutil, socket, tempfile, time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import edge_tts
import httpx
import yt_dlp
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from PIL import Image, ImageDraw, ImageFont

E = os.getenv
BOT = E("BOT_TOKEN", "").strip()
API = f"https://api.telegram.org/bot{BOT}"
TG_SECRET = hashlib.sha256(BOT.encode()).hexdigest()
W, H = (int(x) for x in E("VIDEO_SIZE", "540x960").split("x"))
MAX_SEC = int(E("MAX_SEC", "60"))  # độ dài tối đa của video (giây)
MAX_QUEUE = int(E("MAX_QUEUE", "3"))  # số video xử lý/chờ cùng lúc
COOLDOWN = int(E("COOLDOWN", "60"))  # giãn cách giữa 2 video của cùng một người (giây)
RATE = E("TTS_RATE", "+8%")
ROOT = Path(E("WORK_DIR", "/tmp/vd"))
ROOT.mkdir(parents=True, exist_ok=True)
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans{}.ttf"
VOICES = {
    "vi": {"nu": "vi-VN-HoaiMyNeural", "nam": "vi-VN-NamMinhNeural"},
    "en": {"nu": "en-US-AriaNeural", "nam": "en-US-GuyNeural"},
}
VI = re.compile("[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]", re.I)
EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE00-\uFE0F\u200D\u20E3]+")
KEYS = ("video", "animation", "audio", "voice", "document", "video_note")
SAFE_FMT = {"mov", "mp4", "matroska", "webm", "mp3", "ogg", "wav", "flac", "aac", "avi", "mpegts", "asf"}
COMMANDS = [
    ("giongnam", "Giọng đọc nam"),
    ("giongnu", "Giọng đọc nữ"),
    ("nhacvd", "Nhạc nền: /nhacvd tên bài hát YTB"),
    ("videonguon", "Video nền: gửi video hoặc link"),
    ("laycm", "Tự lấy bài, bình luận hay và tạo video"),
    ("taovd", "Tạo video"),
    ("reset", "Xoá cài đặt"),
    ("help", "Hướng dẫn"),
]
HELP = """Lệnh:
/giongnam - giọng nam
/giongnu - giọng nữ
/nhacvd tên bài hát YTB - nhạc nền
/videonguon link - video nền (hoặc gửi video kèm lệnh)
/laycm - tự lấy bài, bình luận hay và tạo video
/taovd [nội dung] - tạo video
/reset - xoá cài đặt"""

SEM, DL = asyncio.Semaphore(1), asyncio.Semaphore(2)  # render 1 video/lần, tải tối đa 2 file/lần
S, BUSY, LAST, INFO = {}, set(), {}, {}  # trạng thái theo chat, chat đang xử lý, lần cuối, thông tin bot


def st(chat):
    return S.setdefault(chat, {"voice": "nu", "music": None, "bg": None, "items": [], "used": set()})


def drop(p):
    if p:
        Path(p).unlink(missing_ok=True)


# ---------- Tiện ích ----------
async def say(chat, text):
    async with httpx.AsyncClient(timeout=20) as c:
        await c.post(f"{API}/sendMessage", json={"chat_id": chat, "text": text})


async def run(*args):
    p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await p.communicate()
    if p.returncode:
        raise RuntimeError(err.decode(errors="ignore")[-300:] or "ffmpeg lỗi")
    return out.decode()


async def dur(path):
    return float(await run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)))


async def check_media(path):
    """Chỉ nhận file media thật (chặn playlist/văn bản giả mạo)."""
    try:
        cmd = ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_entries", "format=format_name", "-of", "csv=p=0"]
        ok = bool(set((await run(*cmd, str(path))).strip().split(",")) & SAFE_FMT)
    except RuntimeError:
        ok = False
    if not ok:
        drop(path)
        raise RuntimeError("File không hợp lệ.")


def public_url(u):
    """Chỉ cho tải link trỏ ra Internet công cộng (chặn địa chỉ nội bộ)."""
    p = urlparse(u)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    try:
        return all(ipaddress.ip_address(a[4][0]).is_global for a in socket.getaddrinfo(p.hostname, None))
    except Exception:
        return False


def media(msg):
    for m in (msg, msg.get("reply_to_message") or {}):
        if any(k in m for k in KEYS):
            return m


async def tg_file(m, dest):
    f = next(m[k] for k in KEYS if k in m)
    async with httpx.AsyncClient(timeout=120) as c:
        r = (await c.get(f"{API}/getFile", params={"file_id": f["file_id"]})).json()
        if not r.get("ok"):
            raise RuntimeError("Không tải được file (giới hạn 20MB).")
        data = await c.get(f"https://api.telegram.org/file/bot{BOT}/{r['result']['file_path']}")
    if data.status_code != 200:
        raise RuntimeError("Không tải được file.")
    dest.write_bytes(data.content)
    return str(dest)


def ytdl(target, out, audio=True):
    opts = {
        "outtmpl": str(out) + ".%(ext)s",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "max_filesize": 100_000_000,
        "format": "bestaudio/best" if audio else "best[height<=720][ext=mp4]/best[height<=720]/best",
        "match_filter": yt_dlp.utils.match_filter_func("duration <= 600"),
    }
    if E("YT_COOKIES"):  # nội dung file cookies.txt, giúp vượt chặn bot của YouTube
        ck = ROOT / "cookies.txt"
        ck.write_text(E("YT_COOKIES"))
        opts["cookiefile"] = str(ck)
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(target, download=True)
        if info and info.get("entries") is not None:
            info = (info["entries"] or [None])[0]
        if not info:
            raise RuntimeError("Không tìm thấy hoặc video dài quá 10 phút.")
        path = Path(y.prepare_filename(info))
    if not path.exists():
        raise RuntimeError("Tải thất bại hoặc file quá lớn.")
    return path, info.get("title", "")


async def get_media(msg, arg, d, audio):
    """Lấy file từ đính kèm Telegram, hoặc từ YouTube/link. Trả về (đường dẫn, tiêu đề)."""
    name = d / f"{'m' if audio else 'b'}{random.randrange(10**8)}"
    if media(msg):
        path, title = await tg_file(media(msg), name.with_suffix(".bin")), ""
    else:
        async with DL:
            path, title = await asyncio.to_thread(ytdl, f"ytsearch1:{arg}" if audio else arg, name, audio)
        path = str(path)
    await check_media(path)
    return path, title


# ---------- Lấy nội dung hay (Mastodon công khai, không cần khoá) ----------
def tidy(t):
    """Bỏ link, @mention, hashtag, emoji và ký tự thừa để đọc và hiển thị gọn."""
    t = re.sub(r"https?://\S+|@\w+(@[\w.]+)?|(?<!\w)#\w+|(?<!\w):[a-z0-9_]{2,}:(?!\w)", "", t)
    t = EMOJI.sub("", t)
    t = re.sub(r"([!?.…])\1{2,}", r"\1", t)
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\s*\n\s*", "\n", t).strip()


def clean(h):
    return tidy(html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>|</p>", "\n", h))))


def score(p):
    return p.get("favourites_count", 0) * 2 + p.get("reblogs_count", 0) + p.get("replies_count", 0)


async def fetch_content(s, q):
    base = E("MASTODON_URL", "https://mastodon.social").rstrip("/")
    tag = q.strip().lstrip("#").replace(" ", "")
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "threads-video-bot"}) as c:
        url = f"{base}/api/v1/timelines/tag/{tag}" if tag else f"{base}/api/v1/trends/statuses"
        r = await c.get(url, params={"limit": 40})
        r.raise_for_status()
        posts = [
            p for p in r.json()
            if not p.get("sensitive") and p["id"] not in s["used"] and len(clean(p["content"])) >= 40
        ]
        lang = E("CONTENT_LANG", "vi")
        posts = sorted([p for p in posts if p.get("language") == lang] or posts, key=score, reverse=True)
        if not posts:
            raise RuntimeError("Không tìm thấy bài phù hợp. Thử /laycm hashtag hoặc /taovd nội dung.")
        p = posts[0]
        s["used"].add(p["id"])
        ctx = (await c.get(f"{base}/api/v1/statuses/{p['id']}/context")).json()
    cms = sorted(
        (x for x in ctx.get("descendants", []) if len(clean(x["content"])) >= 20 and not x.get("sensitive")),
        key=score, reverse=True,
    )[:3]

    def mk(x):
        return {"user": "@" + x["account"]["acct"].split("@")[0], "text": clean(x["content"])}

    return [mk(p)] + [mk(x) for x in cms]


# ---------- Tạo video ----------
def chunks(text, n=130):
    out, cur = [], ""
    for p in re.split(r"(?<=[.!?…])\s+|\n+", text.strip()):
        p = p.strip()
        if not p:
            continue
        if cur and len(cur) + len(p) > n:
            out.append(cur)
            cur = p
        else:
            cur = f"{cur} {p}".strip()
    return out + [cur] if cur else out


def card(path, user, text):
    """Vẽ thẻ bài đăng kiểu Threads (PNG trong suốt)."""
    fs, pad = W // 17, W // 20
    f = ImageFont.truetype(FONT.format(""), fs)
    fb = ImageFont.truetype(FONT.format("-Bold"), fs)
    cw = int(W * 0.86)
    meter = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    lines, cur = [], ""
    for w in text.split():
        t = f"{cur} {w}".strip()
        if meter.textlength(t, font=f) <= cw - 2 * pad:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    lines.append(cur)
    a, lh = int(fs * 1.7), int(fs * 1.4)
    ch = pad * 2 + a + 16 + len(lines) * lh
    img = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    g = ImageDraw.Draw(img)
    g.rounded_rectangle((0, 0, cw - 1, ch - 1), radius=pad, fill=(255, 255, 255, 240))
    r = random.Random(user)
    g.ellipse((pad, pad, pad + a, pad + a), fill=(r.randrange(40, 190), r.randrange(40, 190), r.randrange(40, 190)))
    g.text((pad + a / 2, pad + a / 2), (user.lstrip("@")[:1] or "?").upper(), font=fb, fill="white", anchor="mm")
    g.text((pad + a + 14, pad + a / 2), user, font=fb, fill=(20, 20, 20), anchor="lm")
    y = pad + a + 16
    for ln in lines:
        g.text((pad, y), ln, font=f, fill=(20, 20, 20))
        y += lh
    img.save(path)


async def make_video(s):
    items = s["items"]
    voice = VOICES["vi" if VI.search(" ".join(i["text"] for i in items)) else "en"][s["voice"]]
    tmp = Path(tempfile.mkdtemp(dir=ROOT))
    try:
        segs, total = [], 0.0  # mỗi đoạn: (mp3, png, thời lượng) -> chữ khớp tiếng chính xác
        for it in items:
            for part in chunks(it["text"]):
                if total >= MAX_SEC:
                    break
                i = len(segs)
                mp3, png = tmp / f"{i}.mp3", tmp / f"{i}.png"
                await edge_tts.Communicate(part, voice, rate=RATE).save(str(mp3))
                d = await dur(mp3)
                card(png, it["user"], part)
                segs.append((mp3, png, d))
                total += d
        if not segs:
            raise RuntimeError("Không có nội dung để đọc.")
        k, out = len(segs), tmp / "video.mp4"
        cmd = ["ffmpeg", "-y", "-v", "error"]
        if s["bg"]:
            cmd += ["-protocol_whitelist", "file", "-stream_loop", "-1", "-i", s["bg"]]
        else:
            cmd += ["-f", "lavfi", "-i", f"color=c=0x15151f:s={W}x{H}:r=24"]
        for mp3, _, _ in segs:
            cmd += ["-i", str(mp3)]
        for _, png, _ in segs:
            cmd += ["-i", str(png)]
        if s["music"]:
            cmd += ["-protocol_whitelist", "file", "-stream_loop", "-1", "-i", s["music"]]
        f = [f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps=24[b0]"]
        t = 0.0
        for i, (_, _, d) in enumerate(segs):
            f.append(
                f"[b{i}][{k + 1 + i}:v]overlay=(W-w)/2:(H-h)/2:enable='between(t,{t:.3f},{t + d:.3f})'[b{i + 1}]"
            )
            t += d
        f.append("".join(f"[{i + 1}:a]" for i in range(k)) + f"concat=n={k}:v=0:a=1[voice]")
        if s["music"]:
            f.append(
                f"[{2 * k + 1}:a]volume=0.12[mu];[voice][mu]amix=inputs=2:duration=first:dropout_transition=0,volume=2[aout]"
            )
            amap = "[aout]"
        else:
            amap = "[voice]"
        cmd += [
            "-filter_complex", ";".join(f), "-map", f"[b{k}]", "-map", amap, "-t", f"{t:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", "-fs", "48000000", str(out),
        ]
        await run(*cmd)
        return out
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


async def send_video(chat, path, caption):
    async with httpx.AsyncClient(timeout=300) as c:
        with open(path, "rb") as fh:
            r = await c.post(
                f"{API}/sendVideo",
                data={"chat_id": chat, "caption": caption, "supports_streaming": "true", "width": W, "height": H},
                files={"video": ("video.mp4", fh, "video/mp4")},
            )
    if not r.is_success:
        raise RuntimeError(f"Gửi video lỗi (HTTP {r.status_code}), có thể file quá 50MB.")


# ---------- Lệnh bot ----------
async def handle(msg):
    chat = msg["chat"]["id"]
    parts = (msg.get("text") or msg.get("caption") or "").split(None, 1)
    if not parts or not parts[0].startswith("/"):
        return
    cmd, arg = parts[0].split("@")[0].lower(), (parts[1].strip() if len(parts) > 1 else "")
    s, d = st(chat), ROOT / str(chat)
    d.mkdir(parents=True, exist_ok=True)
    if cmd in ("/start", "/help"):
        return await say(chat, HELP)
    if cmd in ("/giongnam", "/giongnu"):
        s["voice"] = cmd[6:]
        return await say(chat, "Giọng nam" if s["voice"] == "nam" else "Giọng nữ")
    if chat in BUSY and cmd in ("/nhacvd", "/videonguon", "/reset"):
        return await say(chat, "Đang tạo video, thử lại sau.")
    if cmd == "/reset":
        drop(s["music"])
        drop(s["bg"])
        S.pop(chat, None)
        return await say(chat, "Đã xoá cài đặt")
    if cmd == "/nhacvd":
        q = re.sub(r"\s*\b(ytb|youtube)\b\s*$", "", arg, flags=re.I).strip()
        if q.lower() in ("tat", "tắt"):
            drop(s["music"])
            s["music"] = None
            return await say(chat, "Đã tắt nhạc")
        if not (q or media(msg)):
            return await say(chat, "Cú pháp: /nhacvd tên bài hát YTB")
        await say(chat, "Đang tải nhạc")
        path, title = await get_media(msg, q, d, True)
        drop(s["music"])
        s["music"] = path
        return await say(chat, f"Nhạc: {title}" if title else "Đã nhận nhạc")
    if cmd == "/videonguon":
        if not (media(msg) or arg.startswith("http")):
            return await say(chat, "Gửi video kèm lệnh hoặc /videonguon link")
        if not media(msg) and not await asyncio.to_thread(public_url, arg):
            return await say(chat, "Link không hợp lệ")
        await say(chat, "Đang tải video")
        path, title = await get_media(msg, arg, d, False)
        drop(s["bg"])
        s["bg"] = path
        return await say(chat, f"Video nền: {title}" if title else "Đã nhận video nền")
    if cmd in ("/laycm", "/taovd"):
        replied = (msg.get("reply_to_message") or {}).get("text")
        text = tidy(arg or replied or "")[:2000] if cmd == "/taovd" else ""
        if cmd == "/taovd" and (arg or replied) and not text:
            return await say(chat, "Nội dung trống")
        if chat in BUSY:
            return await say(chat, "Video trước vẫn đang xử lý")
        if len(BUSY) >= MAX_QUEUE:
            return await say(chat, "Bot đang quá tải, thử lại sau")
        wait = COOLDOWN - (time.time() - LAST.get(chat, 0))
        if wait > 0:
            return await say(chat, f"Đợi {int(wait) + 1} giây nữa")
        BUSY.add(chat)
        try:
            if text:
                s["items"] = [{"user": "@" + ((msg.get("from") or {}).get("username") or "ban"), "text": text}]
            elif cmd == "/laycm" or not s["items"]:
                await say(chat, "Đang lấy nội dung")
                s["items"] = await fetch_content(s, arg if cmd == "/laycm" else "")
            credit = ", ".join(sorted({i["user"] for i in s["items"]}))
            await say(chat, "Đang tạo video")
            async with SEM:
                path = await make_video(s)
            s["items"] = []
            try:
                await send_video(chat, path, f"Nguồn: {credit}")
            finally:
                shutil.rmtree(path.parent, ignore_errors=True)
        finally:
            BUSY.discard(chat)
            LAST[chat] = time.time()
        return
    await say(chat, HELP)


async def safe(msg):
    try:
        await handle(msg)
    except Exception as e:
        err = (str(e).replace(BOT, "***")[-300:]) or type(e).__name__
        print("error:", type(e).__name__)
        try:
            await say(msg["chat"]["id"], f"Lỗi: {err}")
        except Exception:
            pass


# ---------- Web (Render) ----------
@asynccontextmanager
async def lifespan(_):
    for p in ROOT.iterdir():  # dọn file tạm còn sót
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
    if not BOT:
        print("Thiếu BOT_TOKEN")
    else:
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                me = (await c.get(f"{API}/getMe")).json()
                if not me.get("ok"):
                    print("BOT_TOKEN không hợp lệ")
                else:
                    INFO["bot"] = "@" + me["result"]["username"]
                    cmds = [{"command": a, "description": b} for a, b in COMMANDS]
                    await c.post(f"{API}/setMyCommands", json={"commands": cmds})  # menu lệnh khi gõ "/"
                    url = E("WEBHOOK_URL") or E("RENDER_EXTERNAL_URL")
                    if url:
                        await c.post(
                            f"{API}/setWebhook",
                            json={"url": url.rstrip("/") + "/tg", "secret_token": TG_SECRET, "allowed_updates": ["message"]},
                        )
        except Exception as e:
            print("startup error:", type(e).__name__)
    yield


app = FastAPI(lifespan=lifespan)


@app.get("/health")
def health():
    return {"ok": True, "bot": INFO.get("bot")}


@app.post("/tg")
async def tg(req: Request, bg: BackgroundTasks, x_telegram_bot_api_secret_token: str = Header("")):
    if not hmac.compare_digest(x_telegram_bot_api_secret_token.encode(), TG_SECRET.encode()):
        raise HTTPException(403)
    if msg := (await req.json()).get("message"):
        bg.add_task(safe, msg)
    return {"ok": True}
