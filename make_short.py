import asyncio
import base64
import json
import os
import subprocess
import textwrap
import edge_tts
import requests
from PIL import Image, ImageDraw, ImageFont

GEMINI_KEY = os.environ["GEMINI_API_KEY"]
CF_ACCOUNT = os.environ["CF_ACCOUNT_ID"]
CF_TOKEN = os.environ["CF_API_TOKEN"]

TOPIC = os.environ.get("TOPIC", "Uzayda bilinen en garip 3 gezegen")
VOICE = os.environ.get("VOICE", "tr-TR-AhmetNeural")
SCENE_COUNT = int(os.environ.get("SCENE_COUNT", "5"))

os.makedirs("work", exist_ok=True)
os.makedirs("output", exist_ok=True)


def smart_upper(text: str) -> str:
    if VOICE.startswith("tr-"):
        return text.replace("i", "İ").replace("ı", "I").upper()
    return text.upper()


def generate_script(topic: str, scene_count: int) -> dict:
    lang = "Türkçe" if VOICE.startswith("tr-") else "İngilizce"
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    prompt = f"""
Konu: "{topic}"
YouTube Shorts için çok akıcı, merak uyandıran bir senaryo yaz.
Kurallar:
- Toplam {scene_count} sahne olsun.
- İlk sahne izleyiciyi ilk 2 saniyede yakalayan güçlü bir kanca (hook) olsun.
- Her sahnenin "narration" alanı 1-2 kısa, vurucu {lang} cümle olsun (toplam video ~35-50 saniye).
- Her sahnenin "image_prompt" alanı İngilizce, sinematik, yüksek detaylı, merkezde net objeli, dikey kompozisyona uygun, yazıs
