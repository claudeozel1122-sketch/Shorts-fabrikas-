import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import textwrap
import time
import edge_tts
import requests
from PIL import Image, ImageDraw, ImageFont

GEMINI_KEY = os.environ["GEMINI_API_KEY"].strip()
CF_ACCOUNT = os.environ["CF_ACCOUNT_ID"].strip()
CF_TOKEN = os.environ["CF_API_TOKEN"].strip()

TOPIC = os.environ.get("TOPIC", "POV: You wake up as a Roman gladiator 5 minutes before entering the Colosseum")
VOICE = os.environ.get("VOICE", "en-US-AndrewNeural")
SCENE_COUNT = int(os.environ.get("SCENE_COUNT", "6"))

# Once gemini-3.5-flash dener; zaman asimi, kota veya baglanti hatasi olursa otomatik flash-lite'a gecer.
CUSTOM_MODEL = os.environ.get("GEMINI_MODEL", "").strip()
MODEL_PRIORITY = [m for m in [CUSTOM_MODEL, "gemini-3.5-flash", "gemini-3.5-flash-lite"] if m]

os.makedirs("work", exist_ok=True)
os.makedirs("output", exist_ok=True)


def smart_upper(text: str) -> str:
    if VOICE.startswith("tr-"):
        return text.replace("i", "İ").replace("ı", "I").upper()
    return text.upper()


def clean_tts_text(text: str) -> str:
    text = re.sub(r"[*_`#<>]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def generate_script(topic: str, scene_count: int) -> dict:
    lang = "Turkish" if VOICE.startswith("tr-") else "English"
    prompt = (
        f'Topic: "{topic}"\n'
        f"Write a gripping, viral YouTube Shorts script in {lang} using an immersive second-person POV survival storytelling style.\n"
        "Rules:\n"
        f"- Exactly {scene_count} scenes.\n"
        "- Scene 1 MUST be an instant 2-second hook dropping the viewer straight into danger or sensory detail (never say 'In this video' or 'Welcome').\n"
        "- Each scene's 'narration' must be 1-2 short, punchy, dramatic sentences (total video ~40-50 seconds).\n"
        "- The final scene must end with a chilling twist or a survival question that sparks comments.\n"
        "- Each scene's 'image_prompt' must be in English: dark cinematic historical realism, moody dramatic lighting, 35mm film grain, ultra detailed, vertical 9:16 composition, centered subject, NO text, NO letters, NO watermark.\n"
        "- 'cover_title' must be a bold 2-4 word viral title in the same language as the narration.\n\n"
        "Return ONLY valid JSON in this exact format:\n"
        '{"cover_title": "SHORT VIRAL TITLE", "scenes": [{"narration": "Sentence here.", "image_prompt": "Dark cinematic historical scene, moody torchlight, 35mm film, ultra detailed, no text"}]}'
    )
    headers = {"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"}
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }

    last_error = None
    for model in MODEL_PRIORITY:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        read_timeout = 50 if "lite" not in model else 60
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
                    time.sleep(3)
                    continue

                data = resp.json()
                parts = data["candidates"][0]["content"]["parts"]
                text_parts = [p["text"] for p in parts if "text" in p and not p.get("thought")]
                raw = (text_parts[-1] if text_parts else parts[-1]["text"]).strip()
                if raw.startswith("```"):
                    raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()

                parsed = json.loads(raw)
                if not isinstance(parsed.get("scenes"), list) or len(parsed["scenes"]) == 0:
                    raise ValueError("Senaryo JSON icinde 'scenes' bos dondu.")
                if not parsed.get("cover_title"):
                    parsed["cover_title"] = topic[:30]

                print(f"Basarili! Kullanilan model: {model}")
                return parsed

            except requests.exceptions.RequestException as e:
                last_error = f"{model} ag/zaman asimi hatasi: {e}"
                print(f"MODEL UYARI: {last_error}")
                time.sleep(2)
            except (KeyError, IndexError, ValueError, json.JSONDecodeError) as e:
                last_error = f"{model} yanit ayristirma hatasi: {e}"
                print(f"MODEL UYARI: {last_error}")
                time.sleep(2)

    raise RuntimeError(f"Hicbir Gemini modeli basarili yanit vermedi. Son hata: {last_error}")


def generate_image(prompt: str, out_path: str):
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    headers = {"Authorization": f"Bearer {CF_TOKEN}", "Content-Type": "application/json"}
    payload = {
        "prompt": f"{prompt}, dark cinematic movie still, realistic lighting, dramatic shadows, 8k, no text, no watermark",
        "steps": 6,
    }
    last_error = None
    for attempt in range(1, 5):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=(15, 90))
            if not resp.ok:
                last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                print(f"CLOUDFLARE UYARI (deneme {attempt}/4): {last_error}")
                time.sleep(attempt * 3)
                continue

            ctype = resp.headers.get("content-type", "")
            if "application/json" in ctype:
                img_b64 = resp.json()["result"]["image"]
                img_bytes = base64.b64decode(img_b64)
            else:
                img_bytes = resp.content

            with open(out_path, "wb") as f:
                f.write(img_bytes)

            with Image.open(out_path) as check_img:
                check_img.verify()
            return
        except Exception as e:
            last_error = str(e)
            print(f"CLOUDFLARE UYARI (deneme {attempt}/4): {last_error}")
            time.sleep(attempt * 3)

    raise RuntimeError(f"Cloudflare gorsel uretimi basarisiz: {last_error}")


async def _edge_tts_once(text: str, voice: str, out_mp3: str, rate: str):
    communicate = edge_tts.Communicate(text, voice, rate=rate)
    await communicate.save(out_mp3)


def make_tts(text: str, out_mp3: str):
    clean = clean_tts_text(text)
    if VOICE.startswith("tr-"):
        fallback_voices = [VOICE, "tr-TR-AhmetNeural", "tr-TR-EmelNeural"]
    else:
        fallback_voices = [
            VOICE,
            "en-US-BrianNeural",
            "en-US-ChristopherNeural",
            "en-US-GuyNeural",
            "en-GB-RyanNeural",
        ]
    voices = list(dict.fromkeys(fallback_voices))

    for attempt in range(1, 4):
        try:
            rate = "+6%" if attempt < 3 else "+0%"
            asyncio.run(_edge_tts_once(clean, voices[0], out_mp3, rate))
            if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 1000:
                return
        except Exception as e:
            print(f"Edge-TTS uyari ({voices[0]}, deneme {attempt}): {e}")
            time.sleep(attempt * 3)

    for alt_voice in voices[1:]:
        try:
            print(f"Yedek ses deneniyor: {alt_voice}")
            asyncio.run(_edge_tts_once(clean, alt_voice, out_mp3, "+5%"))
            if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 1000:
                return
        except Exception as e:
            print(f"Yedek ses uyari ({alt_voice}): {e}")
            time.sleep(2)

    print("Edge-TTS gecici olarak engellendi, gTTS yedegine geciliyor...")
    try:
        from gtts import gTTS
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "gTTS"], check=True)
        from gtts import gTTS

    lang_code = "tr" if VOICE.startswith("tr-") else "en"
    for attempt in range(1, 3):
        try:
            gTTS(text=clean, lang=lang_code, slow=False).save(out_mp3)
            if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 1000:
                return
        except Exception as e:
            print(f"gTTS uyari (deneme {attempt}): {e}")
            time.sleep(3)
    raise RuntimeError("Seslendirme uretilemedi.")


def get_duration(media_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", media_path,
    ]
    out = subprocess.check_output(cmd).decode().strip()
    return max(float(out), 0.5)


def fmt_ass_time(sec: float) -> str:
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def build_subtitles(timings: list, out_ass: str):
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,DejaVu Sans,76,&H0000FFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,6,2,2,60,60,360,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = [header]
    for start, dur, text in timings:
        words = text.split()
        chunks = [" ".join(words[i:i + 3]) for i in range(0, len(words), 3)]
        total_chars = max(sum(len(c) for c in chunks), 1)
        cursor = start
        for chunk in chunks:
            part_dur = dur * (len(chunk) / total_chars)
            t1 = fmt_ass_time(cursor)
            t2 = fmt_ass_time(cursor + part_dur)
            clean = smart_upper(chunk).replace("\n", " ").replace("\\", "").replace("{", "").replace("}", "")
            lines.append(f"Dialogue: 0,{t1},{t2},Default,,0,0,0,,{clean}\n")
            cursor += part_dur

    with open(out_ass, "w", encoding="utf-8") as f:
        f.writelines(lines)


def make_scene_clip(img_path: str, audio_path: str, duration: float, out_mp4: str, index: int):
    fps = 30
    frames = max(int(duration * fps) + 2, 30)
    z_expr = "min(zoom+0.0012,1.18)" if index % 2 == 0 else "if(lte(zoom,1.0),1.18,max(1.001,zoom-0.0012))"
    vf = (
        "scale=1440:2560:force_original_aspect_ratio=increase,"
        "crop=1440:2560,"
        f"zoompan=z='{z_expr}':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps={fps}"
    )
    cmd = [
        "ffmpeg", "-y", "-i", img_path, "-i", audio_path,
        "-vf", vf,
        "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k", "-r", str(fps),
        "-t", f"{duration:.3f}", out_mp4,
    ]
    subprocess.run(cmd, check=True)


def make_thumbnail(img_path: str, title: str, out_png: str):
    img = Image.open(img_path).convert("RGBA")
    target_w, target_h = 1080, 1920
    scale = max(target_w / img.width, target_h / img.height)
    img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)
    left = (img.width - target_w) // 2
    top = (img.height - target_h) // 2
    img = img.crop((left, top, left + target_w, top + target_h))

    overlay = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 100))
    img = Image.alpha_composite(img, overlay).convert("RGB")

    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 96)
    except OSError:
        font = ImageFont.load_default()
    wrapped = textwrap.fill(smart_upper(title), width=14)
    bbox = draw.multiline_textbbox((0, 0), wrapped, font=font, align="center", spacing=18)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = (target_w - tw) // 2
    y = (target_h - th) // 2

    draw.multiline_text(
        (x, y), wrapped, font=font, fill=(255, 230, 0),
        align="center", spacing=18, stroke_width=10, stroke_fill=(0, 0, 0),
    )
    img.save(out_png)


def main():
    print("1/5 Senaryo yazılıyor...")
    script = generate_script(TOPIC, SCENE_COUNT)
    with open("output/senaryo.json", "w", encoding="utf-8") as f:
        json.dump(script, f, ensure_ascii=False, indent=2)

    scenes = script["scenes"]
    clip_paths = []
    timings = []
    current_time = 0.0

    for i, sc in enumerate(scenes):
        print(f"2/5 Sahne {i+1}/{len(scenes)} hazırlanıyor...")
        img_path = f"work/scene_{i}.jpg"
        mp3_path = f"work/scene_{i}.mp3"
        mp4_path = f"work/scene_{i}.mp4"

        generate_image(sc["image_prompt"], img_path)
        make_tts(sc["narration"], mp3_path)
        dur = get_duration(mp3_path) + 0.15

        make_scene_clip(img_path, mp3_path, dur, mp4_path, i)
        clip_paths.append(mp4_path)
        timings.append((current_time, dur, sc["narration"]))
        current_time += dur

    print("3/5 Altyazı oluşturuluyor...")
    ass_path = "work/subtitles.ass"
    build_subtitles(timings, ass_path)

    print("4/5 Sahneler birleştiriliyor ve altyazı gömülüyor...")
    list_path = "work/list.txt"
    with open(list_path, "w", encoding="utf-8") as f:
        for p in clip_paths:
            f.write(f"file '{os.path.abspath(p)}'\n")

    merged = "work/merged.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_path, "-c", "copy", merged], check=True)
    subprocess.run([
        "ffmpeg", "-y", "-i", merged,
        "-vf", f"ass={ass_path}",
        "-c:v", "libx264", "-preset", "fast", "-crf", "20",
        "-c:a", "aac", "-b:a", "192k", "output/shorts.mp4",
    ], check=True)

    print("5/5 Kapak fotoğrafı hazırlanıyor...")
    make_thumbnail("work/scene_0.jpg", script["cover_title"], "output/kapak.png")
    print("Tamamlandı! Çıktılar output/ klasöründe.")


if __name__ == "__main__":
    main()
