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

# Gorsel modelleri (birincil: Leonardo Phoenix 1.0 - gercek negative_prompt + 16:9; yedek: Flux 1 Schnell)
PRIMARY_IMAGE_MODEL = os.environ.get("CF_IMAGE_MODEL", "@cf/leonardo/phoenix-1.0").strip() or "@cf/leonardo/phoenix-1.0"
FALLBACK_IMAGE_MODEL = "@cf/black-forest-labs/flux-1-schnell"

CF_PHOENIX_AVAILABLE = True
CF_FLUX_SUPPORTS_DIMS = True
IMAGE_STATS = {"primary": 0, "fallback": 0}

# Konusma hizi hedefi: dakika basina kelime (Andrew sesi + duraklamalar ile ~5:00 icin)
WORDS_PER_MIN = 163

# Altyazi satir ayarlari
MAX_SUB_CHARS = 42

# Bos sahne tespiti (pozitif prompta asla "no humans/no text" yazilmaz - Pembe Fil hatasini onlemek icin)
EMPTY_HINTS = re.compile(
    r"\b(empty|deserted|abandoned|vacant|uninhabited|unmanned|ghost ship|ghost town|lifeless|still life|solitary)\b",
    re.IGNORECASE,
)
PERSON_HINTS = re.compile(
    r"\b(captain|sailor|sailors|crew|man|men|woman|women|girl|boy|child|keeper|keepers|soldier|soldiers|"
    r"person|people|worker|workers|villager|villagers|hand|hands|portrait|face|faces)\b",
    re.IGNORECASE,
)
PINK_ELEPHANT_RE = re.compile(
    r",?\s*\b(?:zero|no|without(?:\s+any)?)\s+"
    r"(?:people|persons?|humans?|sailors?|crew|figures?|silhouettes?|crowds?|faces?|"
    r"text|letters?|lettering|words?|numbers?|digits?|signs?|signage|banners?|labels?|logos?|watermarks?|"
    r"anachronisms?|modern\s+\w+|plastic\s+\w+|glossy\s+\w+)\b",
    re.IGNORECASE,
)

BASE_NEGATIVE_PROMPT = (
    "text, letters, words, typography, handwriting, calligraphy, signs, signage, shop signs, banners, "
    "labels, numbers, digits, logos, watermark, signature, modern objects, modern boat, motorboat, yacht, "
    "spiral notebook, modern clothing, hoodie, baseball cap, electric light, telephone wires, plastic skin, "
    "glossy 3d render, cgi, cartoon, anime, medieval fantasy armor, fantasy dagger, blurry, deformed, extra limbs"
)
EMPTY_NEGATIVE_PREFIX = (
    "people, person, human, humans, man, woman, child, sailor, sailors, crew, figure, figures, "
    "silhouette, silhouettes, shadow of person, crowd, bystander, face, faces, hands, body, "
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
        "- Keep period vocabulary natural and avoid modern tech slang like 'timestamp' or 'data point' for historical eras.\n"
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
        "VISUAL RULES (ART BIBLE + STRICT POSITIVE-ONLY IMAGE PROMPTS):\n"
        "- First define 'visual_bible': a single locked photographic/cinematic documentary style, consistent color palette, "
        "authentic historical era details, and lighting so every scene looks like it came from the SAME film.\n"
        "- Every scene's 'image_prompt' MUST describe a concrete 16:9 widescreen film frame that matches exactly what that scene's narration is about.\n"
        "- Vary camera angles across consecutive scenes (wide establishing shot, medium atmospheric shot, over-the-shoulder view, "
        "close-up of hands/objects/textures, moody interior shot).\n"
        "- CRITICAL RULE 1 - POSITIVE WORDS ONLY (NO PINK ELEPHANTS): Our image engine has a separate negative_prompt handled in code. "
        "In 'image_prompt', NEVER write negative phrases like 'no people', 'zero people', 'no humans', 'no silhouettes', "
        "'no text', 'no letters', 'no signs', 'no numbers', 'no watermark', or 'no modern objects'. "
        "Describe ONLY what SHOULD be physically visible in the frame.\n"
        "- CRITICAL RULE 2 - EMPTY SCENES: Whenever the narration describes an empty, abandoned, deserted, unmanned, or silent place "
        "(or that everyone vanished / nobody was there), set \"empty_scene\": true. "
        "In that scene's 'image_prompt', write a pure architectural or still-life shot of inanimate objects, empty spaces, weather, and light ONLY. "
        "Do NOT mention people, sailors, villagers, figures, shadows, or silhouettes anywhere in that prompt. "
        "For scenes that intentionally include people, set \"empty_scene\": false.\n"
        "- CRITICAL RULE 3 - EXACT PERIOD OBJECTS (NO GENERIC MODERN NOUNS): Never write bare generic words like 'ship', 'boat', 'book', 'notebook', 'sword', or 'house'. "
        "Always name the exact historical form and material for the exact year and place "
        "(for example: '1872 two-masted wooden sailing brigantine with weathered dark timber hull and canvas sails', "
        "'closed 19th-century dark leather-bound ship ledger on a scarred oak desk', '19th-century brass-hilted naval cutlass').\n"
        "- CRITICAL RULE 4 - AVOID TEXT-PRONE SURFACES: Never frame shopfronts, painted wooden signs, street banners, open handwritten pages, "
        "labeled crates, tombstones, clocks, or painted hull lettering. Focus on natural textures, timber, stone, sea mist, rope, lantern glow, and overcast light.\n"
        "- CRITICAL RULE 5 - PEOPLE & COMPOSITION: When empty_scene is false, show at most 1-3 people, usually from behind, in profile, distant, or just weathered hands at work. "
        "Keep each image_prompt to 25-55 words of concrete visible nouns, lighting, and camera framing only (no abstract words like 'doom' or 'mystery').\n\n"
    )

    schema = (
        "Return ONLY valid JSON matching this exact schema:\n"
        "{\n"
        '  "youtube_title": "High-CTR natural native English title (max 65 chars)",\n'
        '  "youtube_description": "2-3 compelling natural sentences describing the story + 3 relevant hashtags.",\n'
        '  "cover_title": "2 TO 4 WORD PUNCHY THUMBNAIL TEXT",\n'
        '  "visual_bible": {\n'
        '    "style_prefix": "35mm historical documentary film still, muted earthy cinema palette, natural overcast and lantern light, authentic weathered textures, subtle film grain, widescreen 16:9",\n'
        '    "era_constraints": "Exact period architecture, building materials, clothing, tools and landscape of the specific place and year, described in purely positive visual terms"\n'
        "  },\n"
        '  "scenes": [\n'
        '    {"section": "hook", "narration": "Spoken lines here.", "empty_scene": true, "image_prompt": "Wide establishing shot of an abandoned 1872 wooden brigantine drifting in heavy Atlantic fog, slack canvas sails, slick timber deck with coiled hemp rope, moody overcast light"},\n'
        '    {"section": "body", "narration": "Spoken lines here.", "empty_scene": false, "image_prompt": "Close-up of weathered hands lifting a brass oil lantern inside a dark timber cabin, warm flickering light on rough oak planks"},\n'
        '    {"section": "outro", "narration": "Spoken lines here.", "empty_scene": true, "image_prompt": "Atmospheric wide shot of dark gray ocean swells fading into cold sea mist beneath a low overcast sky, distant wooden hull vanishing into fog"}\n'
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


def sanitize_positive_prompt(text: str) -> str:
    """Pozitif prompta yanlislikla sizmis 'no humans/no text' gibi Pembe Fil ifadelerini temizler."""
    cleaned = PINK_ELEPHANT_RE.sub("", text)
    cleaned = re.sub(r"\s*,\s*,+", ", ", cleaned)
    cleaned = re.sub(r"\.\s*\.+", ".", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.")
    return cleaned


def is_empty_scene(scene: dict) -> bool:
    """Sahne bos/terk edilmis bir mekan mi? LLM bayragi veya guvenli anahtar kelime kontrolu."""
    flag = scene.get("empty_scene")
    if isinstance(flag, str):
        flag = flag.strip().lower() == "true"
    if flag is True:
        return True
    if flag is False:
        return False
    prompt_txt = str(scene.get("image_prompt", ""))
    return bool(EMPTY_HINTS.search(prompt_txt)) and not bool(PERSON_HINTS.search(prompt_txt))


def build_positive_prompt(scene_prompt: str, style_prefix: str, era_constraints: str, empty: bool) -> str:
    """Yalnizca gorunmesi istenen somut detaylari iceren temiz pozitif prompt olusturur."""
    clean_scene = sanitize_positive_prompt(scene_prompt)
    clean_style = sanitize_positive_prompt(style_prefix)
    clean_era = sanitize_positive_prompt(era_constraints)

    if empty:
        parts = [
            clean_style,
            "Uninhabited still-life architectural frame, empty quiet scene",
            clean_scene,
            f"Authentic historical materials, architecture and objects: {clean_era}",
            "Photorealistic 35mm documentary cinema frame, natural weathered unmarked surfaces, realistic overcast lighting",
        ]
    else:
        parts = [
            clean_style,
            clean_scene,
            f"Historically authentic period details: {clean_era}",
            "Photorealistic 35mm documentary cinema frame, natural weathered textures, realistic lighting",
        ]
    return ". ".join(p for p in parts if p) + "."


def build_negative_prompt(empty: bool) -> str:
    """Phoenix 1.0 icin yasakli oge listesi (bos sahnelerde insan/siluet engeli eklenir)."""
    if empty:
        return EMPTY_NEGATIVE_PREFIX + BASE_NEGATIVE_PROMPT
    return BASE_NEGATIVE_PROMPT


def _extract_image_bytes(resp: requests.Response) -> bytes:
    ctype = resp.headers.get("content-type", "").lower()
    if "application/json" in ctype:
        data = resp.json()
        img_b64 = data["result"]["image"]
        return base64.b64decode(img_b64)
    return resp.content


def _generate_with_phoenix(positive_prompt: str, negative_prompt: str, raw_path: str) -> tuple:
    global CF_PHOENIX_AVAILABLE
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/{PRIMARY_IMAGE_MODEL}"
    headers = {"Authorization": f"Bearer {CF_TOKEN}", "Content-Type": "application/json"}
    payload = {
        "prompt": positive_prompt,
        "negative_prompt": negative_prompt,
        "width": 1024,
        "height": 576,
        "num_steps": 20,
        "guidance": 4.5,
    }

    last_error = ""
    for attempt in range(1, 3):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=(15, 110))
            if not resp.ok:
                last_error = f"HTTP {resp.status_code}: {resp.text[:220]}"
                print(f"PHOENIX UYARI (deneme {attempt}/2): {last_error}")
                if resp.status_code in (400, 403, 404):
                    CF_PHOENIX_AVAILABLE = False
                    return False, last_error
                time.sleep(attempt * 3)
                continue

            img_bytes = _extract_image_bytes(resp)
            if len(img_bytes) < 2000:
                last_error = f"Bos veya bozuk yanit ({len(img_bytes)} byte)"
                print(f"PHOENIX UYARI (deneme {attempt}/2): {last_error}")
                time.sleep(2)
                continue

            with open(raw_path, "wb") as f:
                f.write(img_bytes)
            return True, ""
        except Exception as e:
            last_error = str(e)
            print(f"PHOENIX UYARI (deneme {attempt}/2): {last_error}")
            time.sleep(attempt * 3)

    return False, last_error


def _generate_with_flux(positive_prompt: str, raw_path: str) -> tuple:
    global CF_FLUX_SUPPORTS_DIMS
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/{FALLBACK_IMAGE_MODEL}"
    headers = {"Authorization": f"Bearer {CF_TOKEN}", "Content-Type": "application/json"}

    last_error = ""
    for attempt in range(1, 5):
        payload = {"prompt": positive_prompt, "steps": 8}
        if CF_FLUX_SUPPORTS_DIMS:
            payload["width"] = 1344
            payload["height"] = 768

        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=(15, 90))
            if not resp.ok:
                if CF_FLUX_SUPPORTS_DIMS and resp.status_code == 400:
                    print("Flux ozel boyut desteklemedi, standart 1024x1024 + 8 step moduna geciliyor...")
                    CF_FLUX_SUPPORTS_DIMS = False
                    continue
                last_error = f"HTTP {resp.status_code}: {resp.text[:220]}"
                print(f"FLUX UYARI (deneme {attempt}/4): {last_error}")
                time.sleep(attempt * 3)
                continue

            img_bytes = _extract_image_bytes(resp)
            if len(img_bytes) < 2000:
                last_error = f"Bos veya bozuk yanit ({len(img_bytes)} byte)"
                print(f"FLUX UYARI (deneme {attempt}/4): {last_error}")
                time.sleep(2)
                continue

            with open(raw_path, "wb") as f:
                f.write(img_bytes)
            return True, ""
        except Exception as e:
            last_error = str(e)
            print(f"FLUX UYARI (deneme {attempt}/4): {last_error}")
            time.sleep(attempt * 3)

    return False, last_error


def generate_image(scene_prompt: str, style_prefix: str, era_constraints: str, out_path: str, empty: bool = False):
    positive_prompt = build_positive_prompt(scene_prompt, style_prefix, era_constraints, empty)
    negative_prompt = build_negative_prompt(empty)
    raw_path = out_path + ".raw.img"

    phoenix_err = ""
    if CF_PHOENIX_AVAILABLE:
        ok, phoenix_err = _generate_with_phoenix(positive_prompt, negative_prompt, raw_path)
        if ok:
            try:
                prepare_widescreen_image(raw_path, out_path)
                if os.path.exists(raw_path):
                    os.remove(raw_path)
                IMAGE_STATS["primary"] += 1
                print(f"  -> Gorsel hazir [{PRIMARY_IMAGE_MODEL}]")
                return
            except Exception as e:
                phoenix_err = f"Gorsel isleme hatasi: {e}"
                print(f"PHOENIX UYARI: {phoenix_err}")
                if os.path.exists(raw_path):
                    os.remove(raw_path)

        print(f"  -> {PRIMARY_IMAGE_MODEL} basarisiz, yedek modele geciliyor: {FALLBACK_IMAGE_MODEL}")

    ok, flux_err = _generate_with_flux(positive_prompt, raw_path)
    if ok:
        prepare_widescreen_image(raw_path, out_path)
        if os.path.exists(raw_path):
            os.remove(raw_path)
        IMAGE_STATS["fallback"] += 1
        print(f"  -> Gorsel hazir [{FALLBACK_IMAGE_MODEL} yedek]")
        return

    raise RuntimeError(f"Gorsel uretimi basarisiz. Phoenix: {phoenix_err} | Flux: {flux_err}")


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


# ---------------------------------------------------------------------------
# ALTYAZI: noktalama geri yukleme + dogal satir bolme
# ---------------------------------------------------------------------------

SENTENCE_ABBREVIATIONS = {"mr.", "mrs.", "ms.", "dr.", "st.", "vs.", "etc.", "no.", "jr.", "sr.", "prof."}

# Satir sonunda birakilmamasi gereken zayif kelimeler
WEAK_LINE_END = {
    "a", "an", "the", "of", "to", "in", "on", "at", "by", "for", "with", "from", "into", "onto", "over",
    "and", "but", "or", "so", "nor", "yet", "that", "than", "as", "if", "when", "while", "because",
    "his", "her", "their", "its", "my", "your", "our", "this", "these", "those", "some", "any",
    "i", "you", "he", "she", "it", "we", "they", "was", "were", "is", "are", "be", "been", "had", "has", "have",
    "not", "no", "very", "just",
}


def _norm_word(s: str) -> str:
    """Karsilastirma icin: sadece harf/rakam, kucuk harf (noktalama ve kesme isareti atilir)."""
    return "".join(c.lower() for c in s if c.isalnum())


def _bare_word(s: str) -> str:
    return re.sub(r"[^\w']", "", s.lower()).strip("'")


def _strip_closers(txt: str) -> str:
    return txt.rstrip("\"'\u201d\u2019)]}")


def _ends_sentence(txt: str) -> bool:
    t = _strip_closers(txt)
    if not t or t[-1] not in ".?!\u2026":
        return False
    return t.lower() not in SENTENCE_ABBREVIATIONS


def _ends_clause(txt: str) -> bool:
    t = _strip_closers(txt)
    return bool(t) and t[-1] in ",;:"


def _line_len(words: list) -> int:
    return len(" ".join(w[2] for w in words))


def align_words_to_text(word_events: list, text: str) -> list:
    """
    Edge-TTS WordBoundary kelimelerini (noktalamasiz) TTS'e giden orijinal metinle hizalar.
    Cikti: [(start, end, 'Display,'), ...] -> noktalama, kesme isareti ve buyuk harfler geri gelir.
    Hizalanamayan kelime ham haliyle birakilir (altyazi asla bozulmaz).
    """
    stream_chars = []
    stream_idx = []
    for i, ch in enumerate(text):
        if ch.isalnum():
            stream_chars.append(ch.lower())
            stream_idx.append(i)
    stream = "".join(stream_chars)
    n_text = len(text)

    aligned = []
    pos = 0
    prev_end = 0

    for ws, we, wtxt in word_events:
        w = _norm_word(wtxt)
        if not w:
            continue

        if stream.startswith(w, pos):
            start = pos
        else:
            start = stream.find(w, pos, pos + 80)
        if start < 0:
            aligned.append([ws, we, wtxt])
            continue

        b = stream_idx[start]
        e = stream_idx[start + len(w) - 1] + 1
        pos = start + len(w)

        if b < prev_end:
            # Zaten ekrandaki bir kelimenin parcasi (ornegin "don" + "t") -> sureyi uzat
            if aligned:
                aligned[-1][1] = max(aligned[-1][1], we)
            continue

        # Kelimenin yapisik noktalama/kesme isaretlerini (bosluga kadar) dahil et
        while b > prev_end and not text[b - 1].isspace():
            b -= 1
        while e < n_text and not text[e].isspace():
            e += 1

        aligned.append([ws, we, text[b:e]])
        prev_end = e

    return [(a[0], a[1], a[2]) for a in aligned]


def _fake_word_events(text: str, dur: float) -> list:
    """Kelime zaman damgasi yoksa (gTTS yedegi) kelimeleri karakter oranina gore sureye dagitir."""
    toks = text.split()
    total = max(sum(len(t) for t in toks), 1)
    cursor = 0.0
    events = []
    for t in toks:
        d = dur * (len(t) / total)
        events.append((cursor, cursor + d, t))
        cursor += d
    return events


def _split_balanced(words: list) -> list:
    """Cok uzun bir parcayi, zayif kelimede bitirmeden ve dengeli sekilde birden fazla satira boler."""
    if len(words) < 2 or _line_len(words) <= MAX_SUB_CHARS:
        return [words]

    best_k = None
    best_score = None
    for k in range(1, len(words)):
        left, right = words[:k], words[k:]
        score = abs(_line_len(left) - _line_len(right))
        if _bare_word(left[-1][2]) in WEAK_LINE_END:
            score += 40
        if _ends_clause(left[-1][2]):
            score -= 12
        if len(left) == 1 or len(right) == 1:
            score += 25
        if best_score is None or score < best_score:
            best_score = score
            best_k = k

    return _split_balanced(words[:best_k]) + _split_balanced(words[best_k:])


def _merge_short_units(units: list) -> list:
    """Cok kisa parcalari (1-2 kelime) sigiyorsa yanindakiyle birlestirir: 'Nobody came. Not that night.'"""
    merged = []
    buf = []
    for unit in units:
        if not buf:
            buf = list(unit)
            continue
        combined = buf + unit
        if (len(buf) < 3 or _line_len(buf) < 16) and _line_len(combined) <= MAX_SUB_CHARS:
            buf = combined
        else:
            merged.append(buf)
            buf = list(unit)
    if buf:
        merged.append(buf)

    # Sondaki minik artik parcayi bir oncekine yapistir (sigiyorsa)
    while len(merged) >= 2 and len(merged[-1]) < 3 and _line_len(merged[-2] + merged[-1]) <= MAX_SUB_CHARS:
        last = merged.pop()
        merged[-1] = merged[-1] + last
    return merged


def group_word_events(word_events: list, offset: float, fallback_text: str, fallback_dur: float) -> list:
    """
    Kelime zaman damgalarini noktalamayi geri koyarak dogal belgesel altyazi satirlarina gruplar:
    cumle sonu -> yan cumle (virgul vb.) sonu -> dengeli bolme (zayif kelimede bitirmeden, max ~42 karakter).
    """
    clean = clean_tts_text(fallback_text)

    words = []
    if word_events:
        words = align_words_to_text(word_events, clean)
    if not words:
        words = _fake_word_events(clean, fallback_dur)
    if not words:
        return []

    # 1) Cumle sonlarindan, 2) yan cumle sonlarindan parcala
    units = []
    sentence = []
    for w in words:
        sentence.append(w)
        if _ends_sentence(w[2]):
            units.append(sentence)
            sentence = []
    if sentence:
        units.append(sentence)

    clauses = []
    for sent in units:
        cur = []
        for w in sent:
            cur.append(w)
            if _ends_clause(w[2]):
                clauses.append(cur)
                cur = []
        if cur:
            clauses.append(cur)

    # 3) Kisa parcalari birlestir, uzunlari dengeli bol
    lines = []
    for unit in _merge_short_units(clauses):
        lines.extend(_split_balanced(unit))

    dialogues = []
    for line in lines:
        if not line:
            continue
        t1 = offset + line[0][0]
        t2 = offset + max(line[-1][1], line[0][0] + 0.25) + 0.10
        text = " ".join(w[2] for w in line)
        dialogues.append((t1, t2, text))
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


def make_scene_clip(img_path: str, audio_path: str, duration: float, out_mp4: str, index: int,
                    fade_in: bool = False, fade_out: bool = False):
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

    vf_parts = [
        f"zoompan=z='{z_expr}':d={frames}:x='{x_expr}':y='{y_expr}':s=1280x720:fps={fps}",
        "eq=contrast=1.05:brightness=-0.02:saturation=0.90",
        "vignette=PI/5",
    ]

    # Siyah fade SADECE videonun basinda (ilk sahne) ve sonunda (son sahne); ara sahneler temiz kesme
    if fade_in:
        fi = min(0.5, duration * 0.2)
        vf_parts.append(f"fade=t=in:st=0:d={fi:.2f}")
    if fade_out:
        fo = min(0.8, duration * 0.3)
        vf_parts.append(f"fade=t=out:st={max(0.0, duration - fo):.2f}:d={fo:.2f}")

    vf = ",".join(vf_parts)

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
    print(f"Gorsel motoru: {PRIMARY_IMAGE_MODEL} (yedek: {FALLBACK_IMAGE_MODEL})")
    script = generate_script(TOPIC, DURATION_MIN)
    with open("output/senaryo.json", "w", encoding="utf-8") as f:
        json.dump(script, f, ensure_ascii=False, indent=2)

    vb = script.get("visual_bible", {})
    style_prefix = vb.get(
        "style_prefix",
        "35mm historical documentary film still, muted earthy cinema palette, realistic overcast and lantern light, film grain, 16:9 widescreen",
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
        empty = is_empty_scene(sc)
        if empty:
            print("  -> Bos mekan sahnesi: negative_prompt insan/siluet engeli aktif")

        generate_image(img_prompt, style_prefix, era_constraints, img_path, empty=empty)
        word_events = make_tts_with_words(narration, mp3_path)
        speech_dur = get_duration(mp3_path)
        pause = 0.25 if i < 3 else 0.45
        clip_dur = speech_dur + pause

        make_scene_clip(
            img_path, mp3_path, clip_dur, mp4_path, i,
            fade_in=(i == 0), fade_out=(i == len(scenes) - 1),
        )
        actual_clip_dur = get_duration(mp4_path)
        clip_paths.append(mp4_path)

        scene_dialogues = group_word_events(word_events, current_time, narration, speech_dur)
        all_dialogues.extend(scene_dialogues)
        current_time += actual_clip_dur

    print(
        f"Gorsel motor ozeti: {IMAGE_STATS['primary']} sahne [{PRIMARY_IMAGE_MODEL}], "
        f"{IMAGE_STATS['fallback']} sahne [{FALLBACK_IMAGE_MODEL} yedek]"
    )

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
        f"IMAGE MODELS: primary={IMAGE_STATS['primary']} ({PRIMARY_IMAGE_MODEL}), fallback={IMAGE_STATS['fallback']} ({FALLBACK_IMAGE_MODEL})\n"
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
