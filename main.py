import asyncio, json, logging, mimetypes, re, secrets
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select, desc
from sqlalchemy.orm import Session

from config import (
    BOT_TOKEN, ADMIN_IDS, CHANNEL_ID, CHANNEL_URL,
    WEBAPP_URL, MEDIA_DIR, PORT
)
from db import init_db, SessionLocal, User, Gift, Media
from auth import get_user_from_init_data
import bot as bot_module

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if BOT_TOKEN:
        async def safe_bot():
            try:
                await bot_module.run_bot()
            except Exception as e:
                log.exception("bot crashed: %s", e)
        asyncio.create_task(safe_bot())
    yield

app = FastAPI(lifespan=lifespan)

# ---------- deps ----------

def get_user_id(x_telegram_init_data: str = Header(default="")) -> int:
    user = get_user_from_init_data(x_telegram_init_data)
    if not user:
        raise HTTPException(401, "invalid initData")
    return int(user["id"])

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# ---------- static ----------

STATIC_DIR = Path(__file__).parent / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

@app.get("/")
async def index():
    f = STATIC_DIR / "index.html"
    if f.exists():
        return FileResponse(f)
    return JSONResponse({"ok": True, "note": "put index.html in static/"})

# ---------- helpers ----------

async def resolve_recipient(to: str) -> tuple[int | None, str | None]:
    to = to.strip()
    if re.fullmatch(r"-?\d+", to):
        return int(to), None
    username = to[1:] if to.startswith("@") else to
    try:
        chat = await bot_module.bot.get_chat("@" + username)
        return chat.id, username
    except Exception as e:
        log.warning("resolve %s failed: %s", to, e)
        return None, username

def username_of(db: Session, tg_id: int) -> str:
    u = db.get(User, tg_id)
    return f"@{u.username}" if u and u.username else str(tg_id)

# ---------- state ----------

@app.get("/api/state")
async def api_state(user_id: int = Depends(get_user_id), db: Session = Depends(get_db)):
    if CHANNEL_ID:
        try:
            member = await bot_module.bot.get_chat_member(CHANNEL_ID, user_id)
            if member.status not in ("member", "administrator", "creator"):
                return {"status": "need_subscription",
                        "is_admin": user_id in ADMIN_IDS,
                        "channel_url": CHANNEL_URL}
        except Exception as e:
            log.warning("channel check failed: %s", e)

    gift = db.execute(
        select(Gift)
        .where(Gift.recipient_id == user_id,
               Gift.status.in_(("approved", "opened")))
        .order_by(desc(Gift.id)).limit(1)
    ).scalar_one_or_none()

    if not gift:
        return {"status": "no_surprise", "is_admin": user_id in ADMIN_IDS}
    return {"status": "has_surprise",
            "is_admin": user_id in ADMIN_IDS,
            "surpriseType": gift.kind}

# ---------- open ----------

@app.post("/api/open")
async def api_open(user_id: int = Depends(get_user_id), db: Session = Depends(get_db)):
    gift = db.execute(
        select(Gift)
        .where(Gift.recipient_id == user_id,
               Gift.status.in_(("approved", "opened")))
        .order_by(desc(Gift.id)).limit(1)
    ).scalar_one_or_none()
    if not gift:
        raise HTTPException(404, "no surprise")

    was_approved = gift.status == "approved"
    if was_approved:
        gift.status = "opened"
        gift.opened_at = datetime.utcnow()
        db.commit()

    media = [{"type": m.type, "url": f"/api/media/{m.id}"} for m in gift.media]

    if was_approved:
        asyncio.create_task(bot_module.notify_user(
            gift.sender_id, "👀 Получатель открыл ваш подарок!"
        ))

    return {"text": gift.text, "media": media, "thanked": gift.thanked_at is not None}

# ---------- thanks ----------

class ThanksIn(BaseModel):
    text: str

@app.post("/api/thanks")
async def api_thanks(body: ThanksIn,
                     user_id: int = Depends(get_user_id),
                     db: Session = Depends(get_db)):
    text = body.text.strip()
    if not text or len(text) > 240:
        raise HTTPException(400, "invalid text")

    gift = db.execute(
        select(Gift)
        .where(Gift.recipient_id == user_id, Gift.status == "opened")
        .order_by(desc(Gift.id)).limit(1)
    ).scalar_one_or_none()
    if not gift:
        raise HTTPException(404, "no opened gift")
    if gift.thanked_at:
        return {"ok": True}

    gift.thanks_text = text
    gift.thanked_at = datetime.utcnow()
    db.commit()

    asyncio.create_task(bot_module.notify_user(
        gift.sender_id, f"💌 Получатель сказал спасибо:\n\n{text}"
    ))
    return {"ok": True}

# ---------- send gift ----------

@app.post("/api/gifts")
async def api_gifts(request: Request,
                    user_id: int = Depends(get_user_id),
                    db: Session = Depends(get_db)):
    form = await request.form()
    to = (form.get("to") or "").strip()
    text = (form.get("text") or "").strip()

    if not to:
        raise HTTPException(400, "укажите получателя")
    if len(text) > 500:
        raise HTTPException(400, "текст слишком длинный")

    files = []
    for key, value in form.multi_items():
        if hasattr(value, "read") and getattr(value, "filename", None):
            files.append(value)
    if not text and not files:
        raise HTTPException(400, "добавьте текст или медиа")
    if len(files) > 5:
        raise HTTPException(400, "максимум 5 файлов")

    recipient_id, recipient_username = await resolve_recipient(to)
    if not recipient_id:
        raise HTTPException(400, "получатель не найден. Он должен сначала запустить бота.")
    if recipient_id == user_id:
        raise HTTPException(400, "нельзя отправить подарок себе")

    gift = Gift(
        sender_id=user_id,
        recipient_id=recipient_id,
        recipient_username=recipient_username,
        text=text,
        status="pending",
        kind="gift" if files else "envelope",
    )
    db.add(gift)
    db.flush()

    for up in files:
        ct = up.content_type or ""
        if ct.startswith("video/"):
            kind, ext = "video", "." + ct.split("/")[1].split(";")[0]
        elif ct.startswith("image/"):
            kind, ext = "image", "." + ct.split("/")[1].split(";")[0]
        else:
            continue

        data = await up.read()
        if len(data) > 20 * 1024 * 1024:
            raise HTTPException(400, "файл больше 20 МБ")

        fname = f"{gift.id}_{secrets.token_hex(6)}{ext}"
        (MEDIA_DIR / fname).write_bytes(data)
        db.add(Media(gift_id=gift.id, type=kind, filename=fname, size=len(data)))

    db.commit()

    sender_label = username_of(db, user_id)
    asyncio.create_task(bot_module.notify_admins(
        f"📦 <b>Новый подарок на модерацию</b>\n"
        f"От: {sender_label} → Кому: {to}\n"
        f"Текст: {text[:200]}"
    ))
    return {"ok": True, "id": gift.id}

# ---------- my gifts ----------

@app.get("/api/my-gifts")
async def api_my_gifts(user_id: int = Depends(get_user_id), db: Session = Depends(get_db)):
    gifts = db.execute(
        select(Gift).where(Gift.sender_id == user_id).order_by(desc(Gift.id))
    ).scalars().all()

    items = []
    for g in gifts:
        label = f"@{g.recipient_username}" if g.recipient_username else str(g.recipient_id)
        items.append({
            "id": g.id,
            "to": label,
            "status": g.status,
            "text": g.text,
            "created_at": g.created_at.isoformat() if g.created_at else "",
        })
    return {"items": items}

# ---------- moderation ----------

def require_admin(user_id: int = Depends(get_user_id)) -> int:
    if user_id not in ADMIN_IDS:
        raise HTTPException(403, "not admin")
    return user_id

@app.get("/api/mod/queue")
async def api_mod_queue(user_id: int = Depends(require_admin), db: Session = Depends(get_db)):
    gifts = db.execute(
        select(Gift).where(Gift.status == "pending").order_by(desc(Gift.id))
    ).scalars().all()

    items = []
    for g in gifts:
        items.append({
            "id": g.id,
            "from": username_of(db, g.sender_id),
            "to": f"@{g.recipient_username}" if g.recipient_username else str(g.recipient_id),
            "text": g.text,
            "media": [{"type": m.type, "url": f"/api/media/{m.id}"} for m in g.media],
            "created_at": g.created_at.isoformat() if g.created_at else "",
        })
    return {"items": items}

@app.post("/api/mod/{gift_id}/approve")
async def api_mod_approve(gift_id: int,
                          user_id: int = Depends(require_admin),
                          db: Session = Depends(get_db)):
    g = db.get(Gift, gift_id)
    if not g or g.status != "pending":
        raise HTTPException(404, "not found or already moderated")

    g.status = "approved"
    g.moderated_by = user_id
    g.moderated_at = datetime.utcnow()
    db.commit()

    asyncio.create_task(bot_module.notify_user(
        g.recipient_id,
        "🎁 Вам новогодний сюрприз! Откройте приложение.",
        "Открыть сюрприз",
    ))
    return {"ok": True}

@app.post("/api/mod/{gift_id}/reject")
async def api_mod_reject(gift_id: int,
                         user_id: int = Depends(require_admin),
                         db: Session = Depends(get_db)):
    g = db.get(Gift, gift_id)
    if not g or g.status != "pending":
        raise HTTPException(404, "not found")

    g.status = "rejected"
    g.moderated_by = user_id
    g.moderated_at = datetime.utcnow()
    db.commit()

    asyncio.create_task(bot_module.notify_user(
        g.sender_id, "❌ Ваш подарок отклонён модератором."
    ))
    return {"ok": True}

# ---------- media ----------

@app.get("/api/media/{media_id}")
async def api_media(media_id: int, db: Session = Depends(get_db)):
    m = db.get(Media, media_id)
    if not m:
        raise HTTPException(404, "not found")
    path = MEDIA_DIR / m.filename
    if not path.exists():
        raise HTTPException(404, "file gone")
    ct = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    return FileResponse(path, media_type=ct)

# ---------- run ----------

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT)
