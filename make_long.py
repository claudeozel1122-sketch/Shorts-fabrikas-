import asyncio
import base64
import inspect
import json
import math
import os
import re
import struct
import subprocess
import sys
import textwrap
import time
import wave
import edge_tts
import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

GEMINI_KEY = os.environ["GEMINI_API_KEY"].strip()
CF_ACCOUNT = os.environ["CF_ACCOUNT_ID"].strip()
CF_TOKEN = os.environ["CF_API_TOKEN"].strip()

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

TOPIC = os.environ.get("TOPIC", "What it actually felt like to survive the year 536 AD").strip()
DURATION_MIN = max(3, min(10, int(os.environ.get("DURATION_MIN", "5"))))
VOICE = os.environ.get("VOICE", "en-US-AndrewNeural").strip()
SUBTITLES_ON = os.environ.get("SUBTITLES", "on").strip().lower() != "off"

CUSTOM_MODEL = os.environ.get("GEMINI_MODEL", "").strip()
MODEL_PRIORITY = [m for m in [CUSTOM_MODEL, "gemini-3.5-flash", "gemini-3.5-flash-lite"] if m]

CF_SUPPORTS_DIMS = True

os.makedirs("work", exist_ok=True)
os.makedirs("output", exist_ok=True)


def clean_tts_text(text: str) -> str:
    text = re.sub(r"[*_`#<>\[\]]", "", text)
    text = text.replace("—", ", ").replace("–", ", ")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def send_telegram_message(text: str):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=30)
    except Exception as e:
        print("Telegram mesaj uyari:", e)


def send_telegram_photo(photo_path: str, caption: str):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    try:
        with open(photo_path, "rb") as f:
            resp = requests.post(
                url,
                data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption[:1024]},
                files={"photo": f},
                timeout=60,
            )
            if not resp.ok:
                print("Telegram foto uyari:", resp.status_code, resp.text[:250])
    except Exception as e:
        print("Telegram foto uyari:", e)


def send_telegram_video(video_path: str, caption: str):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return
    size_mb = os.path.getsize(video_path) / (1024 * 1024)
    upload_path = video_path

    # Telegram Bot API 50 MB siniri icin otomatik sikistirma korumasi
    if size_mb > 47.5:
        print(f"Video {size_mb:.1f} MB, Telegram 50 MB siniri icin optimize ediliyor...")
        dur = get_duration(video_path)
        target_total_kbps = int((45.0 * 8 * 1024) / max(dur, 10))
        audio_kbps = 96
        video_kbps = max(450, min(1400, target_total_kbps - audio_kbps))
        tg_path = "work/telegram_ready.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-i", video_path,
            "-c:v", "libx264", "-preset", "fast",
            "-b:v", f"{video_kbps}k", "-maxrate", f"{int(video_kbps * 1.15)}k", "-bufsize", f"{video_kbps * 2}k",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-c:a", "aac", "-b:a", f"{audio_kbps}k", tg_path,
        ], check=True)
        upload_path = tg_path
        size_mb = os.path.getsize(upload_path) / (1024 * 1024)
        print(f"Telegram kopyasi hazir: {size_mb:.1f} MB")

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendVideo"
    try:
        with open(upload_path, "rb") as f:
            resp = requests.post(
                url,
                data={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "caption": caption[:1024],
                    "width": 1280,
                    "height": 720,
                    "supports_streaming": "true",
                },
                files={"video": f},
                timeout=300,
            )
            if not resp.ok:
                print("Telegram video uyari:", resp.status_code, resp.text[:300])
                send_telegram_message("Video uretildi ancak Telegram yuklemesinde sorun cikti. GitHub Artifacts kismini kontrol edebilirsin.")
            else:
                print("Video Telegram sohbetine basariyla gonderildi!")
    except Exception as e:
        print("Telegram video hatasi:", e)


def generate_script(topic: str, duration_min: int) -> dict:
    # 3 hizli kanca sahnesi (~6-8 sn) + ana bolum sahneleri (~12-15 sn) + 2 kapanis sahnesi
    body_scenes = max(12, int(duration_min * 4) - 3)
    total_scenes = 3 + body_scenes + 2
    target_words = duration_min * 145

    prompt = (
        f'Topic: "{topic}"\n'
        f"Target spoken duration: ~{duration_min} minutes (~{target_words} words total across exactly {total_scenes} scenes).\n\n"
        "ROLE: You are an elite native English YouTube documentary writer (style of LEMMiNO, Fall of Civilizations, History Dose, Fern).\n\n"
        "LANGUAGE RULES (CRITICAL - NO TEXTBOOK ENGLISH):\n"
        "- Write strictly in natural, idiomatic, spoken native English — the way a sharp, captivating storyteller talks aloud, NOT formal classroom or academic essay English.\n"
        "- Always use natural contractions (you're, it's, don't, didn't, they'd, wasn't, that's, there's).\n"
        "- Ground every idea in concrete sensory details (smells, weights, weather, wages, silence, human habits) instead of vague summaries.\n"
        "- Vary sentence rhythm naturally: mix punchy 3-5 word lines ('Nobody came. Not that night.') with smooth, conversational sentences.\n"
        "- STRICTLY BANNED AI/TEXTBOOK CLICHES: Never use 'delve', 'tapestry', 'testament', 'unveil', 'in conclusion', 'furthermore', 'moreover', 'it is worth noting', 'welcome back', 'in this video', 'little did they know', 'let's dive in', 'in the heart of', 'bustling', 'a symphony of', 'embark on a journey', 'imagine if you will'.\n\n"
        "STRUCTURE & PACING:\n"
        f"- Total scenes: EXACTLY {total_scenes}.\n"
        "- Scenes 1 to 3 (HOOK): Cold open. Drop the viewer straight into a tense, vivid moment. 1-2 tight sentences per scene (~15-22 words each, 6-8 seconds on screen).\n"
        f"- Scenes 4 to {total_scenes - 2} (MAIN STORY): Deep, coherent narrative progression with real historical or factual depth. 2-4 natural spoken sentences per scene (~32-45 words each, 12-16 seconds on screen). Every scene must flow seamlessly from the previous one.\n"
        f"- Scenes {total_scenes - 1} to {total_scenes} (OUTRO): Quiet, haunting closing thought that lingers. NEVER say 'comment below' or 'subscribe'.\n\n"
        "VISUAL CONSISTENCY RULES (ART BIBLE):\n"
        "- First define 'visual_bible': a single locked photographic/cinematic documentary style, consistent color palette, authentic historical era details, and lighting so every scene looks like it came from the SAME film.\n"
        "- Every scene's 'image_prompt' MUST describe a concrete, historically accurate 16:9 widescreen film frame matching that exact scene's narration.\n"
        "- Vary camera angles across consecutive scenes (wide establishing shot, medium atmospheric shot, over-the-shoulder view, close-up of hands/objects/textures, moody interior shot).\n"
        "- Avoid modern anachronisms (e.g., no modern ruins in ancient scenes, no medieval armor in Roman scenes, no plastic glossy AI skin, NO text, NO letters, NO watermarks).\n\n"
        "Return ONLY valid JSON matching this exact schema:\n"
        "{\n"
        '  "youtube_title": "High-CTR natural native English title (max 65 chars)",\n'
        '  "youtube_description": "2-3 compelling natural sentences describing the story + 3 relevant hashtags.",\n'
        '  "cover_title": "2 TO 4 WORD PUNCHY THUMBNAIL TEXT",\n'
        '  "visual_bible": {\n'
        '    "style_prefix": "35mm historical documentary film still, muted earthy cinema palette, natural overcast and firelight, authentic worn textures, subtle film grain, widescreen 16:9",\n'
        '    "era_constraints": "Exact period architecture, clothing, and objects to keep consistent across every shot"\n'
        "  },\n"
        '  "scenes": [\n'
        '    {"section": "hook", "narration": "Spoken lines here.", "image_prompt": "Wide establishing shot of ..."},\n'
        '    {"section": "body", "narration": "Spoken lines here.", "image_prompt": "Close-up of ..."},\n'
        '    {"section": "outro", "narration": "Spoken lines here.", "image_prompt": "Atmospheric wide shot of ..."}\n'
        "  ]\n"
        "}"
    )

    headers = {"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"}
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "maxOutputTokens": 8192,
            "temperature": 0.75,
        },
    }

    last_error = None
    for model in MODEL_PRIORITY:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        read_timeout = 95 if "lite" not in model else 90
        for attempt in range(1, 3):
            print(f"Senaryo modeli deneniyor: {model} (deneme {attempt}/2)")
            try:
                resp = requests.post(url, headers=headers, json=body, timeout=(15, read_timeout))
                if not resp.ok:
                    last_error = f"{model} HTTP {resp.status_code}: {resp.text[:250]}"
                    print(f"MODEL UYARI: {last_error}")
                    if resp.status_code in (400, 401, 403):
                        resp.raise_for_status()
                    if resp.status_code == 404:
                        break
                    time.sleep(4)
                    continue

                data = resp.json()
                parts = data["candidates"][0]["content"]["parts"]
                text_parts = [p["text"] for p in parts if "text" in p and not p.get("thought")]
                raw = (text_parts[-1] if text_parts else parts[-1]["text"]).strip()
                if raw.startswith("```"):
                    raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()

                parsed = json.loads(raw)
                if not isinstance(parsed.get("scenes"), list) or len(parsed["scenes"]) < 5:
                    raise ValueError("Senaryo sahne listesi eksik dondu.")
                if not parsed.get("cover_title"):
                    parsed["cover_title"] = topic[:28].upper()
                if not parsed.get("youtube_title"):
                    parsed["youtube_title"] = topic[:65]
                if not parsed.get("youtube_description"):
                    parsed["youtube_description"] = topic

                print(f"Senaryo hazir! Model: {model} | Sahne sayisi: {len(parsed['scenes'])}")
                return parsed

            except requests.exceptions.RequestException as e:
                last_error = f"{model} ag/zaman asimi: {e}"
                print(f"MODEL UYARI: {last_error}")
                time.sleep(3)
            except (KeyError, IndexError, ValueError, json.JSONDecodeError) as e:
                last_error = f"{model} JSON hatasi: {e}"
                print(f"MODEL UYARI: {last_error}")
                time.sleep(2)

    raise RuntimeError(f"Senaryo uretilemedi. Son hata: {last_error}")


def prepare_widescreen_image(raw_path: str, out_path: str):
    """Gorseli bozulmadan 16:9 (1920x1080) sinematik keskinlige hazirlar."""
    with Image.open(raw_path) as img:
        img = img.convert("RGB")
        target_w, target_h = 1920, 1080
        scale = max(target_w / img.width, target_h / img.height)
        new_w = max(target_w, int(round(img.width * scale)))
        new_h = max(target_h, int(round(img.height * scale)))
        img = img.resize((new_w, new_h), Image.LANCZOS)
        left = (new_w - target_w) // 2
        top = (new_h - target_h) // 2
        img = img.crop((left, top, left + target_w, top + target_h))
        img = img.filter(ImageFilter.UnsharpMask(radius=1.2, percent=90, threshold=3))
        img.save(out_path, quality=94)


def generate_image(scene_prompt: str, style_prefix: str, era_constraints: str, out_path: str):
    global CF_SUPPORTS_DIMS
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    headers = {"Authorization": f"Bearer {CF_TOKEN}", "Content-Type": "application/json"}

    full_prompt = (
        f"{style_prefix}. {scene_prompt}. {era_constraints}. "
        "Photorealistic cinema frame, grounded realistic lighting, natural imperfections, no plastic skin, no text, no letters, no watermark."
    )
    raw_path = out_path + ".raw.jpg"

    last_error = None
    for attempt in range(1, 5):
        payload = {"prompt": full_prompt, "steps": 8}
        if CF_SUPPORTS_DIMS:
            payload["width"] = 1344
            payload["height"] = 768

        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=(15, 90))
            if not resp.ok:
                if CF_SUPPORTS_DIMS and resp.status_code == 400:
                    print("Cloudflare ozel boyut desteklemedi, standart 1024x1024 + 8 step moduna geciliyor...")
                    CF_SUPPORTS_DIMS = False
                    continue
                last_error = f"HTTP {resp.status_code}: {resp.text[:220]}"
                print(f"CLOUDFLARE UYARI (deneme {attempt}/4): {last_error}")
                time.sleep(attempt * 3)
                continue

            ctype = resp.headers.get("content-type", "")
            if "application/json" in ctype:
                img_b64 = resp.json()["result"]["image"]
                img_bytes = base64.b64decode(img_b64)
            else:
                img_bytes = resp.content

            with open(raw_path, "wb") as f:
                f.write(img_bytes)

            prepare_widescreen_image(raw_path, out_path)
            if os.path.exists(raw_path):
                os.remove(raw_path)
            return

        except Exception as e:
            last_error = str(e)
            print(f"CLOUDFLARE UYARI (deneme {attempt}/4): {last_error}")
            time.sleep(attempt * 3)

    raise RuntimeError(f"Gorsel uretimi basarisiz: {last_error}")


async def _edge_tts_stream(text: str, voice: str, out_mp3: str, rate: str):
    kwargs = {"rate": rate}
    try:
        sig = inspect.signature(edge_tts.Communicate.__init__)
        if "boundary" in sig.parameters:
            kwargs["boundary"] = "WordBoundary"
    except Exception:
        pass

    communicate = edge_tts.Communicate(text, voice, **kwargs)
    word_events = []
    with open(out_mp3, "wb") as f:
        async for chunk in communicate.stream():
            ctype = chunk.get("type")
            if ctype == "audio":
                f.write(chunk["data"])
            elif ctype == "WordBoundary":
                start_s = chunk["offset"] / 10_000_000.0
                dur_s = chunk["duration"] / 10_000_000.0
                wtxt = chunk.get("text", "").strip()
                if wtxt:
                    word_events.append((start_s, start_s + dur_s, wtxt))
    return word_events


def make_tts_with_words(text: str, out_mp3: str):
    """Dogal ses + milisaniye hassasiyetinde kelime zaman damgalari uretir."""
    clean = clean_tts_text(text)
    voices = list(dict.fromkeys([
        VOICE,
        "en-US-AndrewNeural",
        "en-US-BrianNeural",
        "en-US-ChristopherNeural",
        "en-GB-RyanNeural",
    ]))

    for attempt in range(1, 4):
        try:
            rate = "-2%" if attempt < 3 else "+0%"
            words = asyncio.run(_edge_tts_stream(clean, voices[0], out_mp3, rate))
            if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 1000:
                return words
        except Exception as e:
            print(f"Edge-TTS uyari ({voices[0]}, deneme {attempt}): {e}")
            time.sleep(attempt * 3)

    for alt_voice in voices[1:]:
        try:
            print(f"Yedek ses deneniyor: {alt_voice}")
            words = asyncio.run(_edge_tts_stream(clean, alt_voice, out_mp3, "-2%"))
            if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 1000:
                return words
        except Exception as e:
            print(f"Yedek ses uyari ({alt_voice}): {e}")
            time.sleep(2)

    print("Edge-TTS engellendi, gTTS yedegine geciliyor...")
    try:
        from gtts import gTTS
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "gTTS"], check=True)
        from gtts import gTTS

    gTTS(text=clean, lang="en", slow=False).save(out_mp3)
    return []


def get_duration(media_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", media_path,
    ]
    out = subprocess.check_output(cmd).decode().strip()
    return max(float(out), 0.5)


def fmt_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def group_word_events(word_events: list, offset: float, fallback_text: str, fallback_dur: float) -> list:
    """Kelime zaman damgalarini temiz belgesel altyazi satirlarina (5-7 kelime) gruplar."""
    dialogues = []
    if word_events:
        chunk_words = []
        chunk_start = None
        chunk_end = None
        for ws, we, wtxt in word_events:
            if chunk_start is None:
                chunk_start = ws
            chunk_words.append(wtxt)
            chunk_end = we
            joined = " ".join(chunk_words)
            ends_sentence = wtxt[-1] in ".?!" if wtxt else False
            ends_clause = (wtxt[-1] in ",;:") and len(chunk_words) >= 4
            if len(chunk_words) >= 6 or len(joined) >= 42 or ends_sentence or ends_clause:
                dialogues.append((offset + chunk_start, offset + max(chunk_end, chunk_start + 0.25), joined))
                chunk_words = []
                chunk_start = None
                chunk_end = None
        if chunk_words and chunk_start is not None:
            dialogues.append((offset + chunk_start, offset + max(chunk_end, chunk_start + 0.25), " ".join(chunk_words)))
        return dialogues

    words = fallback_text.split()
    chunks = [" ".join(words[i:i + 6]) for i in range(0, len(words), 6)]
    total_chars = max(sum(len(c) for c in chunks), 1)
    cursor = offset
    for chunk in chunks:
        part_dur = fallback_dur * (len(chunk) / total_chars)
        dialogues.append((cursor, cursor + part_dur, chunk))
        cursor += part_dur
    return dialogues


def build_subtitles(all_dialogues: list, out_ass: str):
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1280\n"
        "PlayResY: 720\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,DejaVu Sans,34,&H00FFFFFF,&H0000FFFF,&H00000000,&H90000000,-1,0,0,0,100,100,0,0,1,2.6,1.2,2,70,70,42,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = [header]
    for idx, (t1, t2, text) in enumerate(all_dialogues):
        if idx + 1 < len(all_dialogues):
            next_start = all_dialogues[idx + 1][0]
            if t2 > next_start:
                t2 = max(t1 + 0.15, next_start - 0.02)
        clean = text.replace("\n", " ").replace("\\", "").replace("{", "").replace("}", "")
        lines.append(f"Dialogue: 0,{fmt_ass_time(t1)},{fmt_ass_time(t2)},Default,,0,0,0,,{clean}\n")

    with open(out_ass, "w", encoding="utf-8") as f:
        f.writelines(lines)


def generate_ambient_bed(out_wav: str, loop_sec: int = 20):
    """Telifsiz, sicak ve karanlik sinematik belgesel arka plan ambiyansi uretir."""
    sample_rate = 22050
    num_samples = sample_rate * loop_sec
    freqs = [73.40, 110.00, 146.80, 174.60, 220.00]
    amps = [0.36, 0.26, 0.16, 0.10, 0.05]
    buf = bytearray()
    two_pi = 2.0 * math.pi
    for n in range(num_samples):
        t = n / sample_rate
        lfo1 = 0.72 + 0.28 * math.sin(two_pi * 1.0 * t / loop_sec)
        lfo2 = 0.78 + 0.22 * math.sin(two_pi * 2.0 * t / loop_sec + 1.1)
        val = (
            amps[0] * math.sin(two_pi * freqs[0] * t) * lfo1 +
            amps[1] * math.sin(two_pi * freqs[1] * t) * lfo2 +
            amps[2] * math.sin(two_pi * freqs[2] * t) * lfo1 +
            amps[3] * math.sin(two_pi * freqs[3] * t) * lfo2 +
            amps[4] * math.sin(two_pi * freqs[4] * t) * lfo1
        )
        s = max(-1.0, min(1.0, val * 0.42))
        buf += struct.pack("<h", int(s * 32767))

    with wave.open(out_wav, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))


def make_scene_clip(img_path: str, audio_path: str, duration: float, out_mp4: str, index: int):
    fps = 24
    frames = max(int(math.ceil(duration * fps)) + 2, 24)
    mode = index % 4

    # 4 farkli yumusak sinematik kamera hareketi (yavas ve goz yormayan)
    if mode == 0:
        z_expr = f"1.0+0.11*on/{frames}"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif mode == 1:
        z_expr = f"1.11-0.11*on/{frames}"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif mode == 2:
        z_expr = "1.12"
        x_expr = f"(iw-iw/zoom)*on/{frames}"
        y_expr = "ih/2-(ih/zoom/2)"
    else:
        z_expr = "1.12"
        x_expr = f"(iw-iw/zoom)*(1-on/{frames})"
        y_expr = "ih/2-(ih/zoom/2)"

    fade_d = min(0.30, duration * 0.15)
    fade_out_start = max(0.0, duration - fade_d)

    vf = (
        f"zoompan=z='{z_expr}':d={frames}:x='{x_expr}':y='{y_expr}':s=1280x720:fps={fps},"
        "eq=contrast=1.05:brightness=-0.02:saturation=0.90,"
        "vignette=PI/5,"
        f"fade=t=in:st=0:d={fade_d:.2f},"
        f"fade=t=out:st={fade_out_start:.2f}:d={fade_d:.2f}"
    )

    # apad ile ses suresini video suresine tam esitle -> birlestirmede sifir senkron kaymasi
    cmd = [
        "ffmpeg", "-y", "-i", img_path, "-i", audio_path,
        "-vf", vf,
        "-af", "apad",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "160k",
        "-r", str(fps), "-t", f"{duration:.3f}", out_mp4,
    ]
    subprocess.run(cmd, check=True)


def make_thumbnail(img_path: str, title: str, out_png: str):
    """1280x720 sinematik 16:9 YouTube kapak fotografi olusturur."""
    img = Image.open(img_path).convert("RGBA")
    target_w, target_h = 1280, 720
    img = img.resize((target_w, target_h), Image.LANCZOS)

    grad = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grad)
    for y in range(target_h):
        alpha = int(35 + 155 * ((y / target_h) ** 1.7))
        gdraw.line([(0, y), (target_w, y)], fill=(0, 0, 0, alpha))
    img = Image.alpha_composite(img, grad).convert("RGB")

    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 88)
    except OSError:
        font = ImageFont.load_default()

    wrapped = textwrap.fill(title.upper(), width=16)
    bbox = draw.multiline_textbbox((0, 0), wrapped, font=font, align="center", spacing=14)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = (target_w - tw) // 2
    y = int(target_h * 0.64 - th / 2)
    y = max(40, min(target_h - th - 40, y))

    draw.multiline_text(
        (x + 4, y + 5), wrapped, font=font, fill=(0, 0, 0),
        align="center", spacing=14, stroke_width=8, stroke_fill=(0, 0, 0),
    )
    draw.multiline_text(
        (x, y), wrapped, font=font, fill=(248, 224, 128),
        align="center", spacing=14, stroke_width=6, stroke_fill=(12, 12, 12),
    )
    img.save(out_png)


def main():
    print(f"=== 16:9 Uzun Video Fabrikasi Basladi | Konu: {TOPIC} | Hedef: ~{DURATION_MIN} dk ===")
    script = generate_script(TOPIC, DURATION_MIN)
    with open("output/senaryo.json", "w", encoding="utf-8") as f:
        json.dump(script, f, ensure_ascii=False, indent=2)

    vb = script.get("visual_bible", {})
    style_prefix = vb.get(
        "style_prefix",
        "35mm historical documentary film still, muted earthy cinema palette, realistic overcast and firelight, film grain, 16:9 widescreen",
    )
    era_constraints = vb.get("era_constraints", "Historically authentic costumes, architecture, and props")

    scenes = script["scenes"]
    clip_paths = []
    all_dialogues = []
    current_time = 0.0

    for i, sc in enumerate(scenes):
        print(f"[Sahne {i + 1}/{len(scenes)}] Gorsel, ses ve klip hazirlaniyor...")
        img_path = f"work/scene_{i:02d}.jpg"
        mp3_path = f"work/scene_{i:02d}.mp3"
        mp4_path = f"work/scene_{i:02d}.mp4"

        narration = sc["narration"].strip()
        img_prompt = sc["image_prompt"].strip()

        generate_image(img_prompt, style_prefix, era_constraints, img_path)
        word_events = make_tts_with_words(narration, mp3_path)
        speech_dur = get_duration(mp3_path)
        pause = 0.25 if i < 3 else 0.45
        clip_dur = speech_dur + pause

        make_scene_clip(img_path, mp3_path, clip_dur, mp4_path, i)
        actual_clip_dur = get_duration(mp4_path)
        clip_paths.append(mp4_path)

        scene_dialogues = group_word_events(word_events, current_time, narration, speech_dur)
        all_dialogues.extend(scene_dialogues)
        current_time += actual_clip_dur

    print("Sahneler birlestiriliyor...")
    list_path = "work/list.txt"
    with open(list_path, "w", encoding="utf-8") as f:
        for p in clip_paths:
            f.write(f"file '{os.path.abspath(p)}'\n")

    merged = "work/merged.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_path, "-c", "copy", merged], check=True)
    total_dur = get_duration(merged)

    if os.path.exists("music.mp3"):
        print("Repodaki ozel music.mp3 arka plana ekleniyor...")
        bg_audio = "music.mp3"
        bg_vol = "0.11"
    else:
        print("Sinematik karanlik ambiyans sesi olusturuluyor...")
        bg_audio = "work/ambient.wav"
        generate_ambient_bed(bg_audio, loop_sec=20)
        bg_vol = "0.14"

    ass_path = "work/subtitles.ass"
    fade_out_audio = max(0.0, total_dur - 2.0)

    if SUBTITLES_ON:
        print("Milisaniye senkronlu altyazi ve ambiyans birlestiriliyor...")
        build_subtitles(all_dialogues, ass_path)
        filter_complex = (
            f"[0:v]ass={ass_path}[vout];"
            f"[1:a]volume={bg_vol},afade=t=in:st=0:d=2,afade=t=out:st={fade_out_audio:.2f}:d=2[bg];"
            "[0:a][bg]amix=inputs=2:duration=first:dropout_transition=2,dynaudnorm=f=150:g=15[aout]"
        )
        v_map = "[vout]"
    else:
        print("Ambiyans sesi birlestiriliyor...")
        filter_complex = (
            f"[1:a]volume={bg_vol},afade=t=in:st=0:d=2,afade=t=out:st={fade_out_audio:.2f}:d=2[bg];"
            "[0:a][bg]amix=inputs=2:duration=first:dropout_transition=2,dynaudnorm=f=150:g=15[aout]"
        )
        v_map = "0:v"

    final_mp4 = "output/video.mp4"
    cmd = [
        "ffmpeg", "-y", "-i", merged, "-stream_loop", "-1", "-i", bg_audio,
        "-filter_complex", filter_complex,
        "-map", v_map, "-map", "[aout]",
        "-c:v", "libx264", "-preset", "fast", "-crf", "23", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        "-c:a", "aac", "-b:a", "128k",
        "-t", f"{total_dur:.3f}", final_mp4,
    ]
    subprocess.run(cmd, check=True)

    print("16:9 Kapak fotografi hazirlaniyor...")
    make_thumbnail("work/scene_00.jpg", script["cover_title"], "output/kapak.png")

    meta_text = (
        f"YOUTUBE TITLE:\n{script['youtube_title']}\n\n"
        f"DESCRIPTION:\n{script['youtube_description']}\n\n"
        f"DURATION: {int(total_dur // 60)}m {int(total_dur % 60)}s\n"
    )
    with open("output/youtube_bilgileri.txt", "w", encoding="utf-8") as f:
        f.write(meta_text)

    print(f"Tamamlandi! Sure: {int(total_dur // 60)} dk {int(total_dur % 60)} sn")

    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        print("Telegram'a gonderiliyor...")
        send_telegram_photo(
            "output/kapak.png",
            f"🎬 {script['youtube_title']}\n\n{script['youtube_description']}",
        )
        send_telegram_video(
            final_mp4,
            f"✅ Hazir! Sure: {int(total_dur // 60)}:{int(total_dur % 60):02d} | 16:9 HD",
        )


if __name__ == "__main__":
    main()
