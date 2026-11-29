"""Threads Video Bot: tạo video kiểu Threads (giọng đọc nam/nữ, nhạc, video nền) từ nội dung tiếng Việt qua bot Telegram."""
import asyncio, hashlib, hmac, html, ipaddress, os, random, re, shutil, socket, tempfile, time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import edge_tts
import httpx
import yt_dlp
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from PIL import Image, ImageDraw, ImageFont

def load_env(path=".env"):
    """Chạy local: đọc file .env cùng thư mục (không ghi đè biến đã có, bỏ qua giá trị trống)."""
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            if v:
                os.environ.setdefault(k.strip(), v)


load_env()


def E(key, default=""):
    """Đọc biến môi trường; giá trị trống được coi như chưa đặt."""
    return os.getenv(key) or default


BOT = E("BOT_TOKEN", "").strip()
API = f"https://api.telegram.org/bot{BOT}"
TG_SECRET = hashlib.sha256(BOT.encode()).hexdigest()
W, H = (int(x) for x in E("VIDEO_SIZE", "540x960").split("x"))
MAX_SEC = int(E("MAX_SEC", "60"))  # độ dài tối đa của video (giây)
MAX_QUEUE = int(E("MAX_QUEUE", "3"))  # số video xử lý/chờ cùng lúc
COOLDOWN = int(E("COOLDOWN", "60"))  # giãn cách giữa 2 video của cùng một người (giây)
RATE = E("TTS_RATE", "+8%")
UA = "threads-video-bot/1.0"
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
# Nguồn nội dung và kho từ khoá tự chọn (đổi bằng biến môi trường)
VN_QUERIES = E("VN_QUERIES", "tâm sự|chuyện thật|Việt Nam|cuộc sống|hài hước").split("|")
VN_TAGS = E("VN_TAGS", "vietnam,tiếngviệt,việtnam,hànội,sàigòn").split(",")
MUSIC_Q = E("MUSIC_QUERIES", "nhạc việt lofi chill|nhạc việt buồn lofi|nhạc trẻ việt nam hay nhất|vpop lofi").split("|")
BG_Q = E("BG_QUERIES", "minecraft parkour gameplay no copyright|subway surfers gameplay no copyright").split("|")
PEXELS_Q = E("PEXELS_QUERIES", "vietnam|saigon|ha noi|rain city|nature").split("|")
COMMANDS = [
    ("giongnam", "Giọng đọc nam"),
    ("giongnu", "Giọng đọc nữ"),
    ("nhacvd", "Nhạc nền: tên bài hát, link YouTube hoặc bỏ trống để tự chọn"),
    ("videonguon", "Video nền: link, từ khoá hoặc bỏ trống để tự chọn"),
    ("laycm", "Tự lấy bài, bình luận tiếng Việt hay và tạo video"),
    ("taovd", "Tạo video"),
    ("reset", "Xoá cài đặt"),
    ("help", "Hướng dẫn"),
]
HELP = """Lệnh:
/giongnam - giọng nam
/giongnu - giọng nữ
/nhacvd [tên bài hát hoặc link YouTube] - nhạc nền, bỏ trống để tự chọn nhạc Việt
/videonguon [link hoặc từ khoá] - video nền, bỏ trống để tự chọn
/laycm [từ khoá] - tự lấy bài và bình luận tiếng Việt hay, tạo video
/taovd [nội dung] - tạo video
/nhacvd tắt, /videonguon tắt - không dùng nhạc, nền trơn
/reset - xoá cài đặt
Chưa đặt nhạc hoặc video nền thì bot tự chọn."""

SEM, DL = asyncio.Semaphore(1), asyncio.Semaphore(2)  # render 1 video/lần, tải tối đa 2 file/lần
S, BUSY, LAST, INFO = {}, set(), {}, {}  # trạng thái theo chat, chat đang xử lý, lần cuối, thông tin bot


def st(chat):
    # music/bg: None = tự chọn, "off" = không dùng, chuỗi = đường dẫn file
    return S.setdefault(chat, {"voice": "nu", "music": None, "bg": None, "items": [], "used": set()})


def drop(p):
    if p and p != "off":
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


# ---------- Nhạc và video nền ----------
def yt_opts(**kw):
    o = {"quiet": True, "no_warnings": True, "socket_timeout": 30, **kw}
    if E("YT_COOKIES"):  # nội dung file cookies.txt, giúp vượt chặn bot của YouTube
        ck = ROOT / "cookies.txt"
        ck.write_text(E("YT_COOKIES"))
        o["cookiefile"] = str(ck)
    return o


def ytdl(target, out, audio=True):
    fmt = "bestaudio/best" if audio else "bestvideo[height<=720][ext=mp4]/bestvideo[height<=720]/best[height<=720]/best"
    opts = yt_opts(
        outtmpl=str(out) + ".%(ext)s", noplaylist=True, max_filesize=100_000_000, format=fmt,
        match_filter=yt_dlp.utils.match_filter_func("duration <= 600"),
    )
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


def ytauto(query, out, audio):
    """Tìm trên YouTube. Có từ khoá: lấy kết quả đầu hợp lệ. Bỏ trống: chọn ngẫu nhiên từ kho nhạc Việt / video nền."""
    q = query or random.choice(MUSIC_Q if audio else BG_Q)
    lo, hi = (30, 600) if audio else (20, 300)
    with yt_dlp.YoutubeDL(yt_opts(extract_flat=True)) as y:
        entries = (y.extract_info(f"ytsearch15:{q}", download=False) or {}).get("entries") or []
    ok = [e for e in entries if e and lo <= (e.get("duration") or 0) <= hi]
    if not ok:
        raise RuntimeError("Không tìm thấy kết quả phù hợp.")
    e = ok[0] if query else random.choice(ok[:10])
    return ytdl(e.get("url") or "https://www.youtube.com/watch?v=" + e["id"], out, audio)


async def pexels_bg(out):
    """Video nền dọc miễn phí bản quyền từ Pexels (cần PEXELS_API_KEY)."""
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as c:
        r = await c.get(
            "https://api.pexels.com/videos/search",
            headers={"Authorization": E("PEXELS_API_KEY")},
            params={"query": random.choice(PEXELS_Q), "orientation": "portrait", "size": "medium", "per_page": 20},
        )
        r.raise_for_status()
        files = [
            f for v in r.json().get("videos", []) for f in v["video_files"]
            if f.get("file_type") == "video/mp4" and 360 <= (f.get("width") or 0) <= 1080
        ]
        if not files:
            raise RuntimeError("Không tìm thấy video nền.")
        files.sort(key=lambda f: abs(f["width"] - 720))
        data = await c.get(random.choice(files[:8])["link"])
    path = out.with_suffix(".mp4")
    path.write_bytes(data.content)
    return path


async def fetch_asset(msg, arg, d, audio):
    """Lấy nhạc/video nền từ file đính kèm, link, từ khoá hoặc tự chọn. Trả về (đường dẫn, tiêu đề)."""
    name = d / f"{'m' if audio else 'b'}{random.randrange(10**8)}"
    path, title = None, ""
    if media(msg):
        path = await tg_file(media(msg), name.with_suffix(".bin"))
    elif arg.startswith("http"):
        if not await asyncio.to_thread(public_url, arg):
            raise RuntimeError("Link không hợp lệ.")
        async with DL:
            path, title = await asyncio.to_thread(ytdl, arg, name, audio)
    else:
        if not audio and not arg and E("PEXELS_API_KEY"):
            try:
                path, title = await pexels_bg(name), "Pexels"
            except Exception as e:
                print("pexels error:", type(e).__name__)
        if not path:
            async with DL:
                path, title = await asyncio.to_thread(ytauto, arg, name, audio)
    path = str(path)
    await check_media(path)
    return path, title


async def auto_asset(chat, d, audio, tmpf):
    """Tự chọn nhạc/video nền khi người dùng chưa đặt. Lỗi thì bỏ qua, không chặn việc tạo video."""
    try:
        path, _ = await fetch_asset({}, "", d, audio)
        tmpf.append(path)
        return path
    except Exception as e:
        print("auto asset error:", type(e).__name__)
        await say(chat, "Không lấy được nhạc, bỏ qua" if audio else "Không lấy được video nền, dùng nền trơn")


# ---------- Lấy nội dung tiếng Việt hay ----------
def tidy(t):
    """Bỏ link, @mention, hashtag, emoji và ký tự thừa để đọc và hiển thị gọn."""
    t = re.sub(r"https?://\S+|@\w+(@[\w.]+)?|(?<!\w)#\w+|(?<!\w):[a-z0-9_]{2,}:(?!\w)", "", t)
    t = EMOJI.sub("", t)
    t = re.sub(r"([!?.…])\1{2,}", r"\1", t)
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\s*\n\s*", "\n", t).strip()


def clean(h):
    return tidy(html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>|</p>", "\n", h))))


def md(t):
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    return re.sub(r"[*_>`~#]+", "", t)


def is_vi(t):
    """Văn bản tiếng Việt: đủ ký tự có dấu so với độ dài."""
    return len(VI.findall(t)) >= max(3, len(t) // 20)


def score(p):
    return p.get("favourites_count", 0) * 2 + p.get("reblogs_count", 0) + p.get("replies_count", 0)


async def src_threads(c, s, q):
    """Threads API chính thức. Cần THREADS_TOKEN và quyền threads_keyword_search đã được Meta duyệt."""
    tok = E("THREADS_TOKEN")
    if not tok:
        return []
    api = E("THREADS_API", "https://graph.threads.com/v1.0")

    def mk(x):
        return {"user": "@" + (x.get("username") or "threads"), "text": tidy(x["text"])}

    for kw in [q] if q else random.sample(VN_QUERIES, k=min(3, len(VN_QUERIES))):
        r = await c.get(
            f"{api}/keyword_search",
            params={"q": kw, "search_type": "TOP", "media_type": "TEXT", "access_token": tok,
                    "fields": "id,text,username,has_replies,is_reply"},
        )
        r.raise_for_status()
        posts = [
            p for p in r.json().get("data", [])
            if p["id"] not in s["used"] and not p.get("is_reply") and is_vi(p.get("text", "")) and len(tidy(p["text"])) >= 40
        ]
        if not posts:
            continue
        p = posts[0]
        s["used"].add(p["id"])
        cms = []
        if p.get("has_replies"):
            try:
                rr = await c.get(f"{api}/{p['id']}/replies", params={"fields": "id,text,username", "access_token": tok})
                cms = [x for x in rr.json().get("data", []) if is_vi(x.get("text", "")) and len(tidy(x["text"])) >= 20][:3]
            except Exception:
                pass
        return [mk(p)] + [mk(x) for x in cms]
    return []


async def src_reddit(c, s, q):
    """Reddit công khai: bài top trong tuần + bình luận nhiều điểm nhất."""
    cand = []
    for sub in E("REDDIT_SUBS", "VietNam,hanoi,saigon").split(","):
        r = await c.get(f"https://www.reddit.com/r/{sub.strip()}/top.json", params={"t": "week", "limit": 30})
        if r.status_code != 200:
            continue
        for ch in r.json()["data"]["children"]:
            d = ch["data"]
            t = tidy(md(d.get("title", "") + ("\n" + d["selftext"] if d.get("selftext") else "")))
            if d["id"] in s["used"] or d.get("over_18") or len(t) < 40 or not is_vi(t):
                continue
            if q and q.lower() not in t.lower():
                continue
            cand.append((d.get("score", 0), d, t))
    if not cand:
        return []
    _, d, t = max(cand, key=lambda z: z[0])
    s["used"].add(d["id"])
    cms = []
    r = await c.get(f"https://www.reddit.com/comments/{d['id']}.json", params={"sort": "top", "limit": 15, "depth": 1})
    if r.status_code == 200:
        for ch in r.json()[1]["data"]["children"]:
            x = ch["data"]
            xt = tidy(md(x.get("body", "")))
            if ch["kind"] == "t1" and x.get("author") != "AutoModerator" and len(xt) >= 20 and is_vi(xt):
                cms.append((x.get("score", 0), x.get("author", "ban"), xt))
    cms.sort(key=lambda z: z[0], reverse=True)
    return [{"user": "u/" + d["author"], "text": t[:700]}] + [{"user": "u/" + a, "text": xt[:300]} for _, a, xt in cms[:3]]


async def src_mastodon(c, s, q):
    """Mastodon công khai, không cần khoá: lọc bài tiếng Việt theo hashtag."""
    bases = [b.strip().rstrip("/") for b in E("MASTODON_URL", "https://mastodon.social").split(",") if b.strip()]
    tags = [q.strip().lstrip("#").replace(" ", "")] if q else VN_TAGS + [""]
    cand = []
    for base in bases:
        for tag in tags:
            url = f"{base}/api/v1/timelines/tag/{tag}" if tag else f"{base}/api/v1/trends/statuses"
            r = await c.get(url, params={"limit": 40})
            if r.status_code != 200:
                continue
            for p in r.json():
                t = clean(p["content"])
                if p["id"] not in s["used"] and not p.get("sensitive") and len(t) >= 40 and (p.get("language") == "vi" or is_vi(t)):
                    cand.append((score(p), base, p, t))
    if not cand:
        return []
    _, base, p, t = max(cand, key=lambda z: z[0])
    s["used"].add(p["id"])
    ctx = (await c.get(f"{base}/api/v1/statuses/{p['id']}/context")).json()
    cms = []
    for x in ctx.get("descendants", []):
        xt = clean(x["content"])
        if len(xt) >= 20 and not x.get("sensitive") and (x.get("language") == "vi" or is_vi(xt)):
            cms.append((score(x), x, xt))
    cms.sort(key=lambda z: z[0], reverse=True)

    def mk(x, text):
        return {"user": "@" + x["account"]["acct"].split("@")[0], "text": text}

    return [mk(p, t)] + [mk(x, xt) for _, x, xt in cms[:3]]


SRC = {"threads": src_threads, "reddit": src_reddit, "mastodon": src_mastodon}


async def fetch_content(s, q):
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": UA}, follow_redirects=True) as c:
        for name in E("SOURCES", "threads,reddit,mastodon").split(","):
            fn = SRC.get(name.strip())
            if not fn:
                continue
            try:
                items = await fn(c, s, q)
            except Exception as e:
                print("source error:", name, type(e).__name__)
                continue
            if items:
                return items
    raise RuntimeError("Không tìm thấy nội dung tiếng Việt phù hợp. Thử /laycm từ khoá hoặc /taovd nội dung.")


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
    g.text((pad + a / 2, pad + a / 2), (re.sub(r"^(@|u/)", "", user)[:1] or "?").upper(), font=fb, fill="white", anchor="mm")
    g.text((pad + a + 14, pad + a / 2), user, font=fb, fill=(20, 20, 20), anchor="lm")
    y = pad + a + 16
    for ln in lines:
        g.text((pad, y), ln, font=f, fill=(20, 20, 20))
        y += lh
    img.save(path)


async def make_video(items, voice_key, music, bg):
    voice = VOICES["vi" if VI.search(" ".join(i["text"] for i in items)) else "en"][voice_key]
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
        if bg:
            cmd += ["-protocol_whitelist", "file", "-stream_loop", "-1", "-i", bg]
        else:
            cmd += ["-f", "lavfi", "-i", f"color=c=0x15151f:s={W}x{H}:r=24"]
        for mp3, _, _ in segs:
            cmd += ["-i", str(mp3)]
        for _, png, _ in segs:
            cmd += ["-i", str(png)]
        if music:
            cmd += ["-protocol_whitelist", "file", "-stream_loop", "-1", "-i", music]
        f = [f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps=24[b0]"]
        t = 0.0
        for i, (_, _, d) in enumerate(segs):
            f.append(
                f"[b{i}][{k + 1 + i}:v]overlay=(W-w)/2:(H-h)/2:enable='between(t,{t:.3f},{t + d:.3f})'[b{i + 1}]"
            )
            t += d
        f.append("".join(f"[{i + 1}:a]" for i in range(k)) + f"concat=n={k}:v=0:a=1[voice]")
        if music:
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
            s["music"] = "off"
            return await say(chat, "Đã tắt nhạc")
        await say(chat, "Đang tải nhạc")
        path, title = await fetch_asset(msg, q, d, True)
        drop(s["music"])
        s["music"] = path
        return await say(chat, f"Nhạc: {title}" if title else "Đã nhận nhạc")
    if cmd == "/videonguon":
        if arg.lower() in ("tat", "tắt"):
            drop(s["bg"])
            s["bg"] = "off"
            return await say(chat, "Đã tắt video nền")
        await say(chat, "Đang tải video")
        path, title = await fetch_asset(msg, arg, d, False)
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
        tmpf = []
        try:
            if text:
                s["items"] = [{"user": "@" + ((msg.get("from") or {}).get("username") or "ban"), "text": text}]
            elif cmd == "/laycm" or not s["items"]:
                await say(chat, "Đang lấy nội dung")
                s["items"] = await fetch_content(s, arg if cmd == "/laycm" else "")
            credit = ", ".join(sorted({i["user"] for i in s["items"]}))
            music, bg = s["music"], s["bg"]
            if music is None or bg is None:
                await say(chat, "Đang chọn nhạc và video nền")
            music = None if music == "off" else music or await auto_asset(chat, d, True, tmpf)
            bg = None if bg == "off" else bg or await auto_asset(chat, d, False, tmpf)
            await say(chat, "Đang tạo video")
            async with SEM:
                path = await make_video(s["items"], s["voice"], music, bg)
            s["items"] = []
            try:
                await send_video(chat, path, f"Nguồn: {credit}")
            finally:
                shutil.rmtree(path.parent, ignore_errors=True)
        finally:
            for f in tmpf:
                drop(f)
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
