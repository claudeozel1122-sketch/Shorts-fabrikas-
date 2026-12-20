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

# Konusma hizi hedefi: dakika basina kelime (Andrew sesi + duraklamalar ile ~5:00 icin)
WORDS_PER_MIN = 163

# Altyazi satir ayarlari
MAX_SUB_CHARS = 42

# Gorsel kurallari (Flux negatif prompt desteklemedigi icin pozitif/kati ifadeler)
EMPTY_PHRASE = "completely empty, deserted, zero people, no humans, no silhouettes"
NO_TEXT_PHRASE = "blank surfaces, no text, no numbers, no signs, no lettering"
EMPTY_HINTS = re.compile(
    r"\b(empty|deserted|abandoned|vacant|uninhabited|ghost town|nobody|no one|lifeless|unpeopled|barren)\b",
    re.IGNORECASE,
)

os.makedirs("work", exist_ok=True)
os.makedirs("output", exist_ok=True)


def clean_tts_text(text: str) -> str:
    text = re.sub(r"[*_`#<>\[\]]", "", text)
    text = text.replace("—", ", ").replace("–", ", ")
    text = re.sub(r"\s+", " ", text).strip()
    # Tire yuzunden olusan "word , word" ve ",," kaliplarini temizle (altyazi + TTS icin)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r",\s*,+", ",", text)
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
    # 3 hizli kanca sahnesi (~6-8 sn) + ana bolum sahneleri (~12-16 sn) + 2 kapanis sahnesi
    body_scenes = max(12, int(duration_min * 4) - 3)
    total_scenes = 3 + body_scenes + 2
    target_words = int(duration_min * WORDS_PER_MIN)

    # Sahne basina kelime araligi (LLM genelde eksik yazdigi icin alt sinir sert, ust sinir esnek)
    hook_words_each = 20
    outro_words_each = 28
    body_avg = max(30.0, (target_words - 3 * hook_words_each - 2 * outro_words_each) / body_scenes)
    body_lo = int(round(body_avg * 0.95))
    body_hi = int(round(body_avg * 1.20))

    head = (
        f'Topic: "{topic}"\n'
        f"Target spoken duration: {duration_min} minutes. Total narration: AT LEAST {target_words} words "
        f"(aim for about {int(target_words * 1.03)}) across EXACTLY {total_scenes} scenes. "
        f"The voice speaks about {WORDS_PER_MIN} words per minute, so a script that comes in short makes the video too short. "
        "Never undershoot. If you're unsure, write a little longer, not shorter.\n\n"
        "ROLE: You are a native English YouTube documentary writer in the style of LEMMiNO and Fern: calm, plain-spoken, gripping. "
        "Your narration will be read aloud by a text-to-speech voice, so it has to sound like a person talking, not like a book.\n\n"
    )

    language_rules = (
        "LANGUAGE RULES (CRITICAL - REAL SPOKEN ENGLISH, NOT TV-DOCUMENTARY ENGLISH):\n"
        "- Write the way a sharp friend tells a gripping story out loud: plain, direct, conversational, dry and calm. "
        "NOT the polished BBC / History Channel narrator voice. NOT an essay. NOT a textbook.\n"
        "- Use contractions everywhere they fit: wasn't, didn't, couldn't, you'd, they're, it's, that's, there's, he'd, we'll, weren't, hadn't. "
        "A sentence that skips a contraction where one fits sounds stiff.\n"
        "- Use small everyday words: 'start' not 'commence', 'use' not 'utilize', 'about' not 'approximately', 'people' not 'individuals', "
        "'so' not 'consequently', 'but' not 'nevertheless', 'show' not 'demonstrate', 'enough' not 'sufficient', 'got' not 'obtained', "
        "'lots of' not 'numerous', 'after' not 'subsequently'.\n"
        "- Talk to the viewer as 'you' now and then ('You'd wake up cold.'), but don't overdo it.\n"
        "- Sentence rhythm: mix fragments ('Nothing.' 'Not that night.') with normal flowing sentences. "
        "Keep every sentence under about 22 words. Starting a sentence with 'And', 'But' or 'So' is fine.\n"
        "- Punctuation: use ONLY periods, commas, question marks and apostrophes. "
        "NO em dashes, NO semicolons, NO colons, NO parentheses, NO quotation marks, NO emojis, NO lists. "
        "(The subtitles and the voice depend on clean, normal punctuation.)\n"
        "- Ground every idea in a concrete detail: a smell, a weight, a price, the weather, a sound, a habit.\n"
        "- Keep this exact voice in EVERY scene, including the hook and the outro.\n"
        "- STRICTLY BANNED AI/TEXTBOOK CLICHES AND STIFF WORDS: 'delve', 'tapestry', 'testament', 'unveil', 'in conclusion', "
        "'furthermore', 'moreover', 'it is worth noting', 'welcome back', 'in this video', 'little did they know', 'let's dive in', "
        "'in the heart of', 'bustling', 'a symphony of', 'embark on a journey', 'imagine if you will', "
        "'utilize', 'commence', 'individuals', 'consequently', 'nevertheless', 'whilst', 'thus', 'hence', 'therefore', "
        "'numerous', 'subsequently', 'it is believed that', 'it is said that'.\n\n"
        "BAD (formal) vs GOOD (natural spoken) EXAMPLES:\n"
        "1) BAD: \"The inhabitants of the region experienced severe agricultural failure, as the sun's intensity was considerably diminished.\"\n"
        "   GOOD: \"The sun just got weaker. Crops died in the fields. By winter, nobody was asking how to get rich. They were asking how to eat.\"\n"
        "2) BAD: \"It is believed that a volcanic eruption occurred, which resulted in a dust veil that obscured the sky.\"\n"
        "   GOOD: \"Something enormous had gone off, probably a volcano, and it had thrown so much ash into the sky that the sun looked like a pale coin.\"\n"
        "3) BAD: \"The individuals did not possess adequate provisions and were therefore compelled to consume bark.\"\n"
        "   GOOD: \"Nobody had enough food. So they ate what they could find. Bark. Seeds. Whatever was left.\"\n\n"
    )

    structure = (
        "STRUCTURE & PACING:\n"
        f"- Total scenes: EXACTLY {total_scenes}.\n"
        "- Scenes 1 to 3 (HOOK): Cold open. Drop the viewer straight into a tense, vivid moment. "
        "1-2 tight sentences per scene (about 16-24 words each, 6-8 seconds on screen).\n"
        f"- Scenes 4 to {total_scenes - 2} (MAIN STORY): Deep, coherent narrative with real historical or factual depth. "
        f"2-4 natural spoken sentences per scene, {body_lo}-{body_hi} words each (12-16 seconds on screen). "
        f"Never write fewer than {body_lo} words in a main-story scene. Every scene must flow seamlessly from the previous one.\n"
        f"- Scenes {total_scenes - 1} to {total_scenes} (OUTRO): Quiet, haunting closing thought that lingers, 2 sentences each "
        "(about 22-34 words). NEVER say 'comment below' or 'subscribe'.\n\n"
    )

    visual_rules = (
        "VISUAL RULES (ART BIBLE + STRICT IMAGE RULES):\n"
        "- First define 'visual_bible': a single locked photographic/cinematic documentary style, consistent color palette, "
        "authentic historical era details, and lighting so every scene looks like it came from the SAME film.\n"
        "- Every scene's 'image_prompt' MUST describe a concrete 16:9 widescreen film frame that matches exactly what that scene's narration is about.\n"
        "- Vary camera angles across consecutive scenes (wide establishing shot, medium atmospheric shot, over-the-shoulder view, "
        "close-up of hands/objects/textures, moody interior shot).\n"
        "- The image model is weak and very literal. It draws exactly what you write, and it invents people and writing if you let it. So follow these rules strictly:\n"
        "  RULE 1 - EMPTY PLACES: If the narration says a place is empty, abandoned, silent, deserted, or that nobody came or nobody was there, "
        "set \"empty_scene\": true for that scene and its image_prompt MUST contain this exact phrase: "
        f"\"{EMPTY_PHRASE}\". "
        "Describe only architecture, objects, weather, light and textures in that frame. Never mention villagers, figures, crowds, "
        "shadows of people or silhouettes in an empty scene. For every other scene set \"empty_scene\": false.\n"
        "  RULE 2 - NO WRITING OF ANY KIND: every image_prompt MUST end with this exact phrase: "
        f"\"{NO_TEXT_PHRASE}\". "
        "Never make books, scrolls, manuscripts, banners, shop signs, maps, tombstones, coins, inscriptions, calendars or clocks the subject of a frame. "
        "If one must appear, describe it as blank, seen from behind, or out of focus.\n"
        "  RULE 3 - PEOPLE: show at most 1-3 people per frame, usually from behind, in profile, far away, or just their hands. "
        "No crowds, no huge faces staring into the camera. Prefer environments, objects, hands and textures over faces.\n"
        "  RULE 4 - HISTORICAL CONSISTENCY: every image_prompt must be historically correct for the exact place and year of the story. "
        "Name the real materials, buildings, clothing and tools of that region and era (use your era_constraints). "
        "Keep the same location, season and weather as the neighboring scenes unless the narration moves somewhere else. "
        "NO anachronisms: no modern ruins in ancient scenes, no glass windows or chimneys where they didn't exist, "
        "no armor or weapons from the wrong era, no modern fabrics, no electric light, no wires, no plastic, no glossy AI skin.\n"
        "  RULE 5 - ONE CLEAR SUBJECT: each image_prompt is 25-60 words of concrete nouns and visible details only. "
        "No metaphors and no abstract words (no 'despair', 'doom', 'hopelessness'). Describe only what a camera can see.\n\n"
    )

    schema = (
        "Return ONLY valid JSON matching this exact schema:\n"
        "{\n"
        '  "youtube_title": "High-CTR natural native English title (max 65 chars)",\n'
        '  "youtube_description": "2-3 compelling natural sentences describing the story + 3 relevant hashtags.",\n'
        '  "cover_title": "2 TO 4 WORD PUNCHY THUMBNAIL TEXT",\n'
        '  "visual_bible": {\n'
        '    "style_prefix": "35mm historical documentary film still, muted earthy cinema palette, natural overcast and firelight, authentic worn textures, subtle film grain, widescreen 16:9",\n'
        '    "era_constraints": "Exact period architecture, building materials, clothing, tools and landscape of the specific place and year, to keep consistent across every shot"\n'
        "  },\n"
        '  "scenes": [\n'
        '    {"section": "hook", "narration": "Spoken lines here.", "empty_scene": false, "image_prompt": "Wide establishing shot of ... blank surfaces, no text, no numbers, no signs, no lettering"},\n'
        '    {"section": "body", "narration": "Spoken lines here.", "empty_scene": false, "image_prompt": "Close-up of ... blank surfaces, no text, no numbers, no signs, no lettering"},\n'
        '    {"section": "outro", "narration": "Spoken lines here.", "empty_scene": true, "image_prompt": "Atmospheric wide shot of ... completely empty, deserted, zero people, no humans, no silhouettes ... blank surfaces, no text, no numbers, no signs, no lettering"}\n'
        "  ]\n"
        "}"
    )

    prompt = head + language_rules + structure + visual_rules + schema

    headers = {"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"}
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "maxOutputTokens": 16384,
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

                total_words = sum(len(str(s.get("narration", "")).split()) for s in parsed["scenes"])
                est_min = total_words / WORDS_PER_MIN
                print(
                    f"Senaryo hazir! Model: {model} | Sahne sayisi: {len(parsed['scenes'])} | "
                    f"Kelime: {total_words}/{target_words} (~{est_min:.1f} dk)"
                )
                if total_words < target_words * 0.88:
                    print("UYARI: Model hedeften kisa yazdi, video hedef sureden kisa cikabilir.")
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


def is_empty_scene(scene: dict) -> bool:
    """Sahne bos/terk edilmis bir mekan mi? LLM bayragi veya image_prompt anahtar kelimeleri."""
    flag = scene.get("empty_scene")
    if isinstance(flag, str):
        flag = flag.strip().lower() == "true"
    if flag is True:
        return True
    return bool(EMPTY_HINTS.search(str(scene.get("image_prompt", ""))))


def build_image_prompt(scene_prompt: str, style_prefix: str, era_constraints: str, empty: bool) -> str:
    """Flux icin son prompt: bos sahnede insan yasagi, her sahnede yazi yasagi, tarihsel tutarlilik."""
    scene_prompt = scene_prompt.strip().rstrip(".")
    style_prefix = style_prefix.strip().rstrip(".")
    era_constraints = era_constraints.strip().rstrip(".")
    lowered = scene_prompt.lower()

    if empty:
        parts = [style_prefix]
        if EMPTY_PHRASE not in lowered:
            parts.append(EMPTY_PHRASE)
        parts.append(scene_prompt)
        parts.append(f"Historically accurate period details, buildings, objects and materials only, no figures: {era_constraints}")
        parts.append(
            "P
