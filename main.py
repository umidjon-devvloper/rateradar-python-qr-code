"""
════════════════════════════════════════════════════════════════════════
RateRadar — Xona QR-service (mustaqil Python mikroservis)

Vazifasi:
  1. Mehmon (guest) URL'idan har bir xona uchun QR kod rasmi yaratadi:
       {CLIENT_URL}/hotel-service/g?h=<hotel_id>&room=<room>
  2. Rasmni lokal `static/qr/` papkaga saqlaydi va URL qaytaradi (hosting).
     (Tashqi hostingga (S3/imgur) o'tkazmoqchi bo'lsangiz — faqat
      `host_image()` funksiyasini almashtiring.)
  3. Yozuvni RateRadar bazasiga (MongoDB) `hs_room_qrcodes` kolleksiyasiga
     saqlaydi.

Ishga tushirish:
  pip install -r requirements.txt
  uvicorn main:app --reload --port 8000
════════════════════════════════════════════════════════════════════════
"""
import os
import re
import io
from datetime import datetime, timezone
from typing import List, Optional
from urllib.parse import quote

import qrcode
from PIL import Image, ImageDraw, ImageFont
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pymongo import MongoClient, ASCENDING

load_dotenv()

# ─── Konfiguratsiya ─────────────────────────────────────────────────────
MONGODB_URI = os.getenv("MONGODB_URI", "mongodb://localhost:27017/rateradar")
# Mehmon sahifasi (frontend) bazaviy manzili — QR ichidagi URL shu yerga ishora qiladi
CLIENT_URL = os.getenv("CLIENT_URL", "http://localhost:5173").rstrip("/")
# QR rasmlari shu manzildan xizmat qilinadi (hosting URL)
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
PORT = int(os.getenv("PORT", "8000"))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
QR_DIR = os.path.join(BASE_DIR, "static", "qr")
os.makedirs(QR_DIR, exist_ok=True)

# ─── MongoDB ────────────────────────────────────────────────────────────
client = MongoClient(MONGODB_URI)
db = client.get_default_database()
if db is None:  # URI'da db nomi bo'lmasa
    db = client["rateradar"]
col = db["hs_room_qrcodes"]
# Bitta xona = bitta yozuv
col.create_index([("hotel_id", ASCENDING), ("room", ASCENDING)], unique=True)

# ─── FastAPI ────────────────────────────────────────────────────────────
app = FastAPI(title="RateRadar QR Service", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        CLIENT_URL,
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "*",  # dev qulayligi uchun
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")


# ─── Modellar ───────────────────────────────────────────────────────────
class GenerateBody(BaseModel):
    hotel_id: str = Field(..., min_length=1)
    rooms: List[str] = Field(..., min_items=1)
    client_url: Optional[str] = None  # CLIENT_URL ni so'rovdan override qilish (ixtiyoriy)


def _slug(value: str) -> str:
    """Fayl nomi uchun xavfsiz."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", value.strip())


def _now():
    return datetime.now(timezone.utc)


def host_image(png_bytes: bytes, filename: str) -> str:
    """
    QR rasmni 'hostlash' — lokal static papkaga yozadi va URL qaytaradi.
    Tashqi hostingga o'tkazish kerak bo'lsa, shu funksiyani almashtiring
    (masalan S3 ga yuklab, public URL qaytaring).
    """
    path = os.path.join(QR_DIR, filename)
    with open(path, "wb") as f:
        f.write(png_bytes)
    return f"{PUBLIC_BASE_URL}/static/qr/{filename}"


def _load_font(size: int):
    """Tizimdagi fontni topishga harakat qiladi, topilmasa default font."""
    for name in ("arial.ttf", "DejaVuSans.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _wrap_text(draw, text, font, max_width):
    """Matnni max_width kenglikka sig'adigan qatorlarga bo'ladi."""
    lines = []
    line = ""
    for ch in text:
        test = line + ch
        w = draw.textlength(test, font=font)
        if w <= max_width or not line:
            line = test
        else:
            lines.append(line)
            line = ch
    if line:
        lines.append(line)
    return lines


def make_qr_png(data: str, caption: str = None) -> bytes:
    """QR kod + ostida URL matni bilan PNG yaratadi."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(data)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")

    caption = caption if caption is not None else data
    qr_w, qr_h = qr_img.size
    pad = 16
    font = _load_font(18)

    # Matn qatorlarini hisoblash
    tmp = ImageDraw.Draw(qr_img)
    max_text_w = qr_w - 2 * pad
    lines = _wrap_text(tmp, caption, font, max_text_w)
    line_h = (font.getbbox("Ag")[3] - font.getbbox("Ag")[1]) + 6
    text_block_h = line_h * len(lines) + pad

    # Yangi kanvas: QR + matn bloki
    canvas = Image.new("RGB", (qr_w, qr_h + text_block_h), "white")
    canvas.paste(qr_img, (0, 0))

    draw = ImageDraw.Draw(canvas)
    y = qr_h
    for ln in lines:
        w = draw.textlength(ln, font=font)
        draw.text(((qr_w - w) / 2, y), ln, fill="#1f2937", font=font)
        y += line_h

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def _serialize(doc: dict) -> dict:
    doc = dict(doc)
    doc["id"] = str(doc.pop("_id"))
    for k in ("created_at", "updated_at"):
        if isinstance(doc.get(k), datetime):
            doc[k] = doc[k].isoformat()
    return doc


# ─── Endpointlar ────────────────────────────────────────────────────────
@app.get("/health")
def health():
    return {"ok": True, "service": "qr", "client_url": CLIENT_URL}


@app.post("/api/qr/generate")
def generate(body: GenerateBody):
    base = (body.client_url or CLIENT_URL).rstrip("/")
    results = []

    # Dublikat xonalarni olib tashlash, bo'shlarni tashlash
    rooms = []
    seen = set()
    for r in body.rooms:
        r = (r or "").strip()
        if r and r not in seen:
            seen.add(r)
            rooms.append(r)

    if not rooms:
        raise HTTPException(status_code=400, detail="rooms bo'sh")

    for room in rooms:
        target_url = f"{base}/hotel-service/g?h={quote(body.hotel_id)}&room={quote(room)}"
        filename = f"{_slug(body.hotel_id)}_{_slug(room)}.png"
        png = make_qr_png(target_url)
        image_url = host_image(png, filename)

        now = _now()
        col.update_one(
            {"hotel_id": body.hotel_id, "room": room},
            {
                "$set": {
                    "hotel_id": body.hotel_id,
                    "room": room,
                    "target_url": target_url,
                    "image_url": image_url,
                    "image_file": filename,
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )
        doc = col.find_one({"hotel_id": body.hotel_id, "room": room})
        results.append(_serialize(doc))

    # Xona raqami bo'yicha tartiblash (raqamli bo'lsa raqamli, aks holda matn)
    def sort_key(d):
        try:
            return (0, int(d["room"]))
        except (ValueError, TypeError):
            return (1, d["room"])

    results.sort(key=sort_key)
    return {"count": len(results), "items": results}


@app.get("/api/qr/list")
def list_qr(hotel_id: str):
    docs = list(col.find({"hotel_id": hotel_id}))

    def sort_key(d):
        try:
            return (0, int(d["room"]))
        except (ValueError, TypeError):
            return (1, str(d.get("room", "")))

    docs.sort(key=sort_key)
    return {"count": len(docs), "items": [_serialize(d) for d in docs]}


@app.delete("/api/qr/{record_id}")
def delete_qr(record_id: str):
    from bson import ObjectId

    try:
        oid = ObjectId(record_id)
    except Exception:
        raise HTTPException(status_code=400, detail="noto'g'ri id")

    doc = col.find_one({"_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="topilmadi")

    # Rasm faylini ham o'chiramiz
    if doc.get("image_file"):
        try:
            os.remove(os.path.join(QR_DIR, doc["image_file"]))
        except OSError:
            pass

    col.delete_one({"_id": oid})
    return {"ok": True}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=PORT, reload=True)
