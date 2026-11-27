import os
import time
import hmac
import secrets
import json
from typing import Optional
import re
import asyncpg
import jwt
import httpx
import ssl
import hashlib
import uuid
from datetime import datetime, timedelta, timezone
import asyncio
from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response, RedirectResponse
from fastapi import UploadFile, File, Form
from pydantic import BaseModel
from dotenv import load_dotenv
import io
import random
from PIL import Image, ImageOps, ImageChops, ImageDraw, ImageFilter
import html as html_lib
import random as _random
try:
    # Photos from a Mac or an iPhone are HEIC; without this Pillow cannot open them
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:
    print("pillow-heif is not installed: HEIC photos cannot be converted")
import finance as F

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise ValueError("DATABASE_URL is missing")

SECRET_KEY = os.getenv("SECRET_KEY", "super-secret-key-change-me")
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_IDS = [int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]
# Product and order photos live in Telegram. A private channel set here keeps them out of the admins' chats;
# without it the photo goes to the first admin and is deleted right away (the file stays reachable).
PHOTO_STORAGE_CHAT_ID = os.getenv("PHOTO_STORAGE_CHAT_ID", "").strip()

# Product descriptions written by an LLM (Groq, OpenAI-compatible API). Empty key = the button says it is off.
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
# Qwen knew the characters best in our tests but has a small per-minute limit; GPT-OSS takes over when it is busy
GROQ_MODELS = [m.strip() for m in os.getenv("GROQ_MODELS", "qwen/qwen3.8-27b,openai/gpt-oss-120b").split(",") if m.strip()]
# GigaChat works from a server in Russia, where Groq refuses; with its key set it writes the descriptions.
# The free plan gives each model its own allowance, so when the best one runs out the next one answers.
GIGACHAT_AUTH_KEY = os.getenv("GIGACHAT_AUTH_KEY", "").strip()
GIGACHAT_SCOPE = os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS").strip()
GIGACHAT_MODELS = [m.strip() for m in os.getenv("GIGACHAT_MODELS", "GigaChat-2-Max,GigaChat-2-Pro,GigaChat-2").split(",") if m.strip()]
GIGACHAT_TOKEN = {"value": "", "expires": 0.0}

TBANK_TERMINAL_KEY = os.getenv("TBANK_TERMINAL_KEY", "")
TBANK_PASSWORD = os.getenv("TBANK_PASSWORD", "")

# Order e-mails to clients (transactional, sent without marketing consent). Set on Render; empty = e-mails off.
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
MAIL_FROM_NAME = os.getenv("MAIL_FROM_NAME", "Funko Stop")
# With a sending service (Brevo, Unisender) the login is not an address: the letters come from MAIL_FROM
# (e.g. noreply@funkostop.org, the domain verified there), and replies go to MAIL_REPLY_TO.
MAIL_FROM = os.getenv("MAIL_FROM", "").strip() or SMTP_USER
MAIL_REPLY_TO = os.getenv("MAIL_REPLY_TO", "").strip()
SITE_URL = os.getenv("SITE_URL", "https://funkostop.org").rstrip("/")
# A server in Russia reaches Telegram and Groq through a relay abroad: these point at it, the key opens it
TELEGRAM_API = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
GROQ_API = os.getenv("GROQ_API_BASE", "https://api.groq.com").rstrip("/")
RELAY_HEADERS = {"X-Relay-Key": os.getenv("RELAY_KEY")} if os.getenv("RELAY_KEY") else {}

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 365  # 1 year (persistent login)

app = FastAPI(title="Funko Stop Admin Panel")

# SSL context with Russian Trusted CA support (Mincifry)
# Install certs with: sudo bash install_certs.sh
# Then set SSL_CERT_FILE=/etc/ssl/russian-trusted-ca-bundle.pem in .env
def get_ssl_context():
    ca_bundle = os.getenv("SSL_CERT_FILE") or os.getenv("REQUESTS_CA_BUNDLE")
    if ca_bundle and os.path.exists(ca_bundle):
        ctx = ssl.create_default_context(cafile=ca_bundle)
        return ctx
    return True  # default: use system/certifi trust store

SSL_VERIFY = get_ssl_context()


async def notify_admins(text: str):
    """Message every admin in ADMIN_IDS. One admin failing (e.g. never pressed
    Start on the bot) must not stop the others from being notified."""
    if not BOT_TOKEN or not ADMIN_IDS:
        print("TG notify skipped: BOT_TOKEN or ADMIN_IDS not set")
        return
    # a client's nick or e-mail with "_" or "*" breaks Markdown and Telegram refuses the whole message:
    # then the same alert goes again as plain text
    plain = text.replace("**", "")
    async with httpx.AsyncClient(verify=SSL_VERIFY, headers=RELAY_HEADERS) as client:
        for admin_id in ADMIN_IDS:
            try:
                for payload in ({"text": text, "parse_mode": "Markdown"}, {"text": plain}):
                    res = await client.post(
                        f"{TELEGRAM_API}/bot{BOT_TOKEN}/sendMessage",
                        json={"chat_id": admin_id, **payload},
                        timeout=15,
                    )
                    data = res.json()
                    if data.get("ok"):
                        break
                    print(f"TG notify {admin_id} rejected: {data.get('description')}")
                    if "parse entities" not in str(data.get("description")):
                        break
            except Exception as e:
                print(f"TG notify {admin_id} failed: {e}")


IMAGE_CACHE = {}
CACHE_LIMIT = 500

# Active Users Tracking (Heartbeat)
active_sessions = {}

def update_user_session(request: Request, user: dict = None):
    dev_id = request.headers.get("x-device-id")
    if not dev_id:
        if user:
            dev_id = f"{user['role']}_{user['id']}"
        else:
            dev_id = request.client.host if (request and request.client) else "unknown"
    active_sessions[dev_id] = datetime.utcnow()

def get_online_count():
    now = datetime.utcnow()
    cutoff = now - timedelta(seconds=60)
    for sid, last_seen in list(active_sessions.items()):
        if last_seen < cutoff:
            del active_sessions[sid]
    return max(1, len(active_sessions))

# Security
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/login")

pool = None

@app.on_event("startup")
async def startup():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL)
    app.state.cleanup_task = asyncio.create_task(unpaid_orders_loop())
    app.state.finance_baseline = asyncio.create_task(finance_baseline())
    app.state.mystery_task = asyncio.create_task(mystery_flush_loop())
    # Add archived column if it doesn't exist yet
    async with pool.acquire() as db:
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS archived BOOLEAN DEFAULT FALSE")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_date TEXT")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS cost_price INTEGER DEFAULT 0")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_cost INTEGER DEFAULT 0")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS customer_name TEXT DEFAULT ''")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS customer_phone TEXT DEFAULT ''")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS customer_tg TEXT DEFAULT ''")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_type TEXT DEFAULT '50%'")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tbank_payment_id TEXT DEFAULT ''")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS checkout_note TEXT DEFAULT ''")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT now()")
        # one checkout makes one order per position; they share one payment and carry the first order's id here
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS group_id INTEGER")
        # a one-time code the bot exchanges for the client's Telegram (the cabinet's "Привязать Telegram")
        await db.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS tg_link_code TEXT")
        await db.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS tg_link_expires TIMESTAMPTZ")
        # a client pays the rest of several orders at once from the cabinet
        await db.execute("""
            CREATE TABLE IF NOT EXISTS extra_payments (
                id SERIAL PRIMARY KEY,
                client_id INTEGER NOT NULL,
                order_ids INTEGER[] NOT NULL,
                amounts INTEGER[] NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                tbank_payment_id TEXT,
                created_at TIMESTAMPTZ DEFAULT now(),
                paid_at TIMESTAMPTZ
            )
        """)
        # when a product was last edited: the catalog shows recently changed series first
        await db.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ")
        # sale rules of a product (drops, mystery boxes): a limit per cabinet, no promo codes, full prepayment only
        await db.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS max_per_client INTEGER")
        # a promo code that works even on products where promo codes are turned off
        await db.execute("ALTER TABLE site_promos ADD COLUMN IF NOT EXISTS all_products BOOLEAN NOT NULL DEFAULT FALSE")
        # the last delivery choice of a client: the next checkout starts with it filled in
        await db.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS delivery_method TEXT DEFAULT ''")
        await db.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS delivery_address TEXT DEFAULT ''")
        await db.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS no_promo BOOLEAN DEFAULT FALSE")
        await db.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS full_prepay BOOLEAN DEFAULT FALSE")
        # the product of an order (one figure per order since checkouts split): the per-cabinet limit counts these
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS product_id INTEGER")
        await db.execute("CREATE TABLE IF NOT EXISTS login_throttle (key TEXT PRIMARY KEY, fails INTEGER NOT NULL DEFAULT 0, locked_until DOUBLE PRECISION NOT NULL DEFAULT 0, updated DOUBLE PRECISION NOT NULL DEFAULT 0)")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_status TEXT DEFAULT 'pending'")
        await db.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS full_name TEXT DEFAULT ''")
        await db.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS first_name TEXT DEFAULT ''")
        await db.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS last_name TEXT DEFAULT ''")
        await db.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS phone TEXT DEFAULT ''")
        await db.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS tg_username TEXT DEFAULT ''")
        await db.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS email TEXT DEFAULT ''")
        await db.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS marketing_consent BOOLEAN DEFAULT FALSE")
        await db.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS description TEXT DEFAULT ''")
        await db.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS stock_qty INTEGER")
        await db.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS hidden BOOLEAN DEFAULT FALSE")
        await db.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS link_key TEXT DEFAULT ''")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS stock_items TEXT DEFAULT ''")

        # Ledger (manual income/expense entries)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ledger_entries (
                id SERIAL PRIMARY KEY,
                entry_date TEXT NOT NULL,
                description TEXT DEFAULT '',
                amount INTEGER NOT NULL,
                entry_type TEXT NOT NULL DEFAULT 'expense',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Accounting: planned costs copied into each order, private purchase data of products, history
        for col, typ in (("planned_purchase_cost", "INTEGER"), ("planned_shipping", "INTEGER"), ("purchase_usd", "NUMERIC(10,2)"),
                         ("fx_rate", "NUMERIC(10,4)"), ("product_kind", "TEXT DEFAULT ''"), ("completed_at", "TIMESTAMPTZ")):
            await db.execute(f"ALTER TABLE orders ADD COLUMN IF NOT EXISTS {col} {typ}")
        for col, typ in (("purchase_usd", "NUMERIC(10,2)"), ("planned_shipping_rub", "INTEGER"),
                         ("purchase_source", "TEXT DEFAULT ''"), ("product_kind", "TEXT DEFAULT ''")):
            await db.execute(f"ALTER TABLE products ADD COLUMN IF NOT EXISTS {col} {typ}")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS finance_events (
                id SERIAL PRIMARY KEY,
                created_at TIMESTAMPTZ DEFAULT now(),
                order_id INTEGER,
                kind TEXT NOT NULL,
                amount INTEGER NOT NULL,
                note TEXT DEFAULT ''
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS finance_events_order ON finance_events (order_id)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS owner_withdrawals (
                id SERIAL PRIMARY KEY,
                wd_date TEXT NOT NULL,
                amount INTEGER NOT NULL,
                comment TEXT DEFAULT '',
                created_at TIMESTAMPTZ DEFAULT now()
            )
        """)
        await db.execute("CREATE TABLE IF NOT EXISTS finance_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

        # Photos live in Telegram; a copy of every converted image is kept here, so a restart of the server
        # does not send every visitor's photo request to Telegram again
        await db.execute("CREATE TABLE IF NOT EXISTS photo_cache (key TEXT PRIMARY KEY, data BYTEA NOT NULL, created_at TIMESTAMPTZ DEFAULT now())")

        # The shared click counter of the /mystery page
        await db.execute("CREATE TABLE IF NOT EXISTS site_counters (key TEXT PRIMARY KEY, value BIGINT NOT NULL DEFAULT 0)")
        # The photos in the cells of the mystery boxes page
        await db.execute("CREATE TABLE IF NOT EXISTS mystery_cells (slot INTEGER PRIMARY KEY, photo_id TEXT NOT NULL)")
        # the mystery boxes drop: its time, whether buyers see the countdown, and the product the "Купить" button opens
        await db.execute("CREATE TABLE IF NOT EXISTS mystery_drop (id INTEGER PRIMARY KEY, drop_at TIMESTAMPTZ, public BOOLEAN DEFAULT FALSE, buy_url TEXT DEFAULT '')")

        # Promo codes from the Telegram bot's game (table series_codes belongs to the bot and is only read here)
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS promo_code TEXT DEFAULT ''")
        await db.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS promo_discount INTEGER DEFAULT 0")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS promo_redemptions (
                code TEXT PRIMARY KEY,
                amount INTEGER NOT NULL,
                order_id INTEGER,
                client_id INTEGER,
                used BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMPTZ DEFAULT now()
            )
        """)

        # Admin registers: purchases bought for clients in other shops, and promo codes for those shops
        await db.execute("""
            CREATE TABLE IF NOT EXISTS purchases (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                amount INTEGER DEFAULT 0,
                purchase_date TEXT DEFAULT '',
                track TEXT DEFAULT '',
                kind TEXT DEFAULT 'stock',
                expected_date TEXT DEFAULT '',
                shop TEXT DEFAULT '',
                delivered BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMPTZ DEFAULT now()
            )
        """)
        await db.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS order_number TEXT DEFAULT ''")
        await db.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS email TEXT DEFAULT ''")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS promo_codes (
                id SERIAL PRIMARY KEY,
                code TEXT NOT NULL,
                value INTEGER DEFAULT 0,
                value_kind TEXT DEFAULT 'percent',
                site TEXT DEFAULT '',
                conditions TEXT DEFAULT '',
                created_at TIMESTAMPTZ DEFAULT now()
            )
        """)

        await db.execute("ALTER TABLE promo_codes ADD COLUMN IF NOT EXISTS used BOOLEAN DEFAULT FALSE")

        # Promo codes for this shop, created by the admins; every order that takes one leaves a row in site_promo_uses
        await db.execute("""
            CREATE TABLE IF NOT EXISTS site_promos (
                id SERIAL PRIMARY KEY,
                code TEXT NOT NULL UNIQUE,
                value INTEGER NOT NULL DEFAULT 0,
                value_kind TEXT NOT NULL DEFAULT 'rub',
                max_uses INTEGER NOT NULL DEFAULT 0,
                min_order INTEGER NOT NULL DEFAULT 0,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                note TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ DEFAULT now()
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS site_promo_uses (
                id SERIAL PRIMARY KEY,
                code TEXT NOT NULL,
                order_id INTEGER,
                client_id INTEGER,
                amount INTEGER NOT NULL DEFAULT 0,
                used BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ DEFAULT now()
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS site_promo_uses_code ON site_promo_uses (code)")

        # Catalog tables
        await db.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                id SERIAL PRIMARY KEY,
                name TEXT UNIQUE NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS series (
                id SERIAL PRIMARY KEY,
                name TEXT UNIQUE NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                figure_number TEXT DEFAULT '',
                price INTEGER NOT NULL DEFAULT 0,
                discount_percent INTEGER DEFAULT 0,
                final_price INTEGER NOT NULL DEFAULT 0,
                category TEXT NOT NULL DEFAULT '',
                series TEXT NOT NULL DEFAULT '',
                packs_count INTEGER DEFAULT 0,
                photo_id TEXT DEFAULT '',
                in_stock BOOLEAN DEFAULT TRUE,
                badge TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS badge TEXT DEFAULT ''")

@app.on_event("shutdown")
async def shutdown():
    if pool:
        await mystery_flush()
        await pool.close()

# --- Auth ---
def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

async def get_current_user(request: Request, token: str = Depends(oauth2_scheme)):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        role: str = payload.get("role")
        sub = payload.get("sub")
        if not sub or not role:
            raise HTTPException(status_code=401, detail="Invalid token")
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid token")
    
    async with pool.acquire() as db:
        if role == "admin":
            user = await db.fetchrow("SELECT * FROM users WHERE login_id = $1 AND role = 'admin'", sub)
            if not user:
                raise HTTPException(status_code=401, detail="Admin not found")
            res_user = {"role": "admin", "id": user["id"], "login": sub}
            update_user_session(request, res_user)
            return res_user
        elif role == "client":
            client = await db.fetchrow("SELECT * FROM clients WHERE id = $1", int(sub))
            if not client:
                raise HTTPException(status_code=401, detail="Client not found")
            res_user = {"role": "client", "id": client["id"]}
            update_user_session(request, res_user)
            return res_user
        else:
            raise HTTPException(status_code=401, detail="Invalid role")

def require_admin(user: dict = Depends(get_current_user)):
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user

# --- Models ---
class ClientCreate(BaseModel):
    password: str
    first_name: str = ""
    last_name: str = ""
    full_name: str = ""
    phone: str = ""
    tg_username: str = ""
    email: str = ""

class ClientUpdate(BaseModel):
    password: str = ""
    first_name: str = ""
    last_name: str = ""
    full_name: str = ""
    phone: str = ""
    tg_username: str = ""
    email: str = ""

class ClientSelfUpdate(BaseModel):
    first_name: str = ""
    last_name: str = ""
    phone: str = ""
    tg_username: str = ""
    email: str = ""


def clean_self_update(body: ClientSelfUpdate) -> dict:
    """A client's own contact details, checked as strictly as at checkout."""
    first, last = body.first_name.strip()[:100], body.last_name.strip()[:100]
    if not first:
        raise ValueError("Укажите имя")
    phone = normalize_phone(body.phone)
    if not phone:
        raise ValueError("Укажите настоящий номер телефона с кодом страны, например +7 999 123-45-67 или +375 29 123-45-67")
    email = body.email.strip().lower()[:200]
    if email and not valid_email(email):
        raise ValueError("Укажите корректную электронную почту")
    tg = body.tg_username.strip()[:64]
    if tg and not tg.startswith("@") and not tg.startswith("http"):
        tg = "@" + tg
    return {"first_name": first, "last_name": last, "full_name": f"{first} {last}".strip(), "phone": phone, "tg_username": tg, "email": email}


class OrderCreate(BaseModel):
    client_id: int
    items: str
    total_price: int
    paid_amount: int
    photo_id: str = ""
    order_date: str = ""
    cost_price: int = 0
    delivery_cost: int = 0

class OrderUpdate(BaseModel):
    client_id: Optional[int] = None  # the cabinet the order belongs to; empty keeps the current one
    items: str
    total_price: int
    paid_amount: int
    status: str
    photo_id: str = ""
    order_date: str = ""
    cost_price: int = 0
    delivery_cost: int = 0

class ProductCreate(BaseModel):
    name: str
    figure_number: str = ""
    price: int
    discount_percent: int = 0
    final_price: int = 0
    category: str = ""
    series: str = ""
    packs_count: int = 0
    photo_id: str = ""
    in_stock: bool = True
    badge: str = ""
    description: str = ""
    stock_qty: Optional[int] = None
    hidden: bool = False
    purchase_usd: Optional[float] = None
    planned_shipping_rub: Optional[int] = None
    purchase_source: Optional[str] = None
    product_kind: Optional[str] = None
    max_per_client: Optional[int] = None
    no_promo: Optional[bool] = None
    full_prepay: Optional[bool] = None

class ProductUpdate(BaseModel):
    name: str
    figure_number: str = ""
    price: int
    discount_percent: int = 0
    final_price: int = 0
    category: str = ""
    series: str = ""
    packs_count: int = 0
    photo_id: str = ""
    in_stock: bool = True
    badge: str = ""
    description: str = ""
    stock_qty: Optional[int] = None
    hidden: bool = False
    purchase_usd: Optional[float] = None
    planned_shipping_rub: Optional[int] = None
    purchase_source: Optional[str] = None
    product_kind: Optional[str] = None
    max_per_client: Optional[int] = None
    no_promo: Optional[bool] = None
    full_prepay: Optional[bool] = None

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class PurchaseIn(BaseModel):
    title: str
    description: str = ""
    amount: int = 0
    purchase_date: str = ""
    track: str = ""
    kind: str = "stock"          # 'stock' or 'preorder'
    expected_date: str = ""      # preorders only: when the shop is expected to ship
    shop: str = ""
    delivered: bool = False
    order_number: str = ""       # the order number in the shop we bought from
    email: str = ""              # the shop account the purchase was made with


class PromoCodeIn(BaseModel):
    code: str
    value: int = 0
    value_kind: str = "percent"  # 'percent' or 'rub'
    site: str = ""
    conditions: str = ""
    used: bool = False


def clean_purchase(p: PurchaseIn) -> dict:
    """Validated purchase fields, in column order. Raises ValueError with a message for the admin."""
    title = p.title.strip()
    if not title:
        raise ValueError("Укажите название")
    if p.kind not in ("stock", "preorder"):
        raise ValueError("Неверный тип")
    if p.amount < 0:
        raise ValueError("Сумма не может быть отрицательной")
    for d in (p.purchase_date, p.expected_date):
        if d and not ISO_DATE_RE.match(d):
            raise ValueError("Неверная дата")
    return {
        "title": title[:300], "description": p.description.strip()[:5000], "amount": p.amount,
        "purchase_date": p.purchase_date, "track": p.track.strip()[:200], "kind": p.kind,
        "expected_date": p.expected_date if p.kind == "preorder" else "",
        "shop": p.shop.strip()[:200], "delivered": p.delivered,
        "order_number": p.order_number.strip()[:200], "email": p.email.strip()[:200],
    }


def clean_promo(p: PromoCodeIn) -> dict:
    code = p.code.strip()
    if not code:
        raise ValueError("Укажите промокод")
    if p.value_kind not in ("percent", "rub"):
        raise ValueError("Неверный тип скидки")
    if p.value < 0 or (p.value_kind == "percent" and p.value > 100):
        raise ValueError("Неверный размер скидки")
    return {"code": code[:100], "value": p.value, "value_kind": p.value_kind,
            "site": p.site.strip()[:300], "conditions": p.conditions.strip()[:5000], "used": bool(p.used)}


class LedgerEntryCreate(BaseModel):
    entry_date: str
    description: str = ""
    amount: int
    entry_type: str = "expense"  # 'income' or 'expense'

class QuickOrderCreate(BaseModel):
    client_id: int
    paid_amount: int = 0

class CartItem(BaseModel):
    id: int
    name: str
    figure_number: str = ""
    price: int = 0
    final_price: int = 0
    photo_id: str = ""
    qty: int = 1

def delivery_address_ok(method, comment):
    """Everything except self-pickup needs a city and a pick-up point."""
    return "самовывоз" in (method or "").lower() or len((comment or "").strip()) >= 2


class CheckoutRequest(BaseModel):
    items: list[CartItem]
    customer_name: str = ""
    first_name: str = ""
    last_name: str = ""
    phone: str
    telegram: str
    email: str
    marketing_consent: bool = False
    payment_type: str = "50%"
    delivery_method: str = ""
    comment: str = ""
    promo_code: str = ""

# --- T-Bank Payment Helpers ---
def tbank_generate_token(params: dict) -> str:
    filtered = {k: v for k, v in params.items() if k not in ("Shops", "DATA", "Receipt", "Items")}
    filtered["Password"] = TBANK_PASSWORD
    sorted_pairs = sorted(filtered.items(), key=lambda x: x[0])
    # T-Bank signs booleans as true/false; Python would write True/False and the webhook token would never match
    concat = "".join(("true" if v is True else "false" if v is False else str(v)) for _, v in sorted_pairs)
    return hashlib.sha256(concat.encode("utf-8")).hexdigest()

UNPAID_ORDER_MINUTES = 60


async def tbank_init_payment(amount_kopecks: int, order_id: int, description: str) -> dict:
    params = {
        "TerminalKey": TBANK_TERMINAL_KEY,
        "Amount": amount_kopecks,
        "OrderId": str(order_id),
        "Description": description[:250],
    }

    def signed(p):
        return {**p, "Token": tbank_generate_token(p)}

    # the payment link dies with the unpaid order, so nobody can pay for an order that is already gone
    due = (datetime.now(timezone(timedelta(hours=3))) + timedelta(minutes=UNPAID_ORDER_MINUTES)).strftime("%Y-%m-%dT%H:%M:%S+03:00")
    async with httpx.AsyncClient(verify=SSL_VERIFY) as client:
        resp = (await client.post("https://securepay.tinkoff.ru/v2/Init", json=signed({**params, "RedirectDueDate": due}), timeout=15)).json()
        if not resp.get("Success"):
            print(f"T-Bank Init with a link lifetime failed, retrying without it: {resp}")
            resp = (await client.post("https://securepay.tinkoff.ru/v2/Init", json=signed(params), timeout=15)).json()
        return resp


async def expire_unpaid_orders(db, minutes=UNPAID_ORDER_MINUTES + 15):
    """Remove checkout orders that never got paid and give their stock back. Returns how many were removed."""
    ids = await db.fetch(
        "SELECT id FROM orders WHERE status = $1 AND payment_status = 'pending' AND created_at < now() - ($2 * interval '1 minute')",
        AWAITING_PAYMENT, minutes)
    removed = 0
    for row in ids:
        # one atomic claim: a payment confirmed meanwhile changes the status, and then nothing is deleted
        stock = await db.fetchrow(
            "DELETE FROM orders WHERE id = $1 AND status = $2 AND payment_status = 'pending' RETURNING stock_items",
            row["id"], AWAITING_PAYMENT)
        if stock is None:
            continue
        removed += 1
        if stock["stock_items"]:
            await restore_stock(db, parse_stock_items(stock["stock_items"]))
        await release_promo(db, row["id"])
    return removed


async def unpaid_orders_loop():
    while True:
        await asyncio.sleep(300)
        try:
            async with pool.acquire() as db:
                n = await expire_unpaid_orders(db)
                if n:
                    print(f"Removed {n} unpaid order(s) and returned their stock")
        except Exception as e:
            print(f"unpaid orders cleanup failed: {e}")

# --- Public Health / Ping (for cron-job keep-alive) ---
@app.get("/health")
@app.get("/ping")
async def health_check():
    return Response(content="OK", media_type="text/plain")

@app.post("/api/ping")
async def ping_user(request: Request, user: dict = Depends(get_current_user)):
    update_user_session(request, user)
    return {"online_count": get_online_count()}

THROTTLE_LIMITS = {"u": 10, "ip": 20}  # failed logins per account name / per client address
THROTTLE_LOCK_SECONDS = 900
THROTTLE_FORGET_SECONDS = 3600


def throttle_after_failure(fails, locked_until, updated, now, limit, lock_seconds=THROTTLE_LOCK_SECONDS, forget_seconds=THROTTLE_FORGET_SECONDS):
    """New (fails, locked_until) after one more failed login. Old failures fade after an hour or once a lock has ended."""
    if locked_until and locked_until <= now:
        fails, locked_until = 0, 0.0
    elif not locked_until and now - updated > forget_seconds:
        fails = 0
    fails += 1
    if fails >= limit:
        locked_until = now + lock_seconds
    return fails, locked_until


def client_ip(request):
    """The real visitor address: Cloudflare sets CF-Connecting-IP; otherwise the first X-Forwarded-For hop."""
    ip = request.headers.get("cf-connecting-ip") or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return (ip or (request.client.host if request.client else "unknown"))[:64]


async def throttle_is_blocked(db, keys, now):
    row = await db.fetchval("SELECT 1 FROM login_throttle WHERE key = ANY($1::text[]) AND locked_until > $2 LIMIT 1", keys, now)
    return bool(row)


async def throttle_register_failure(db, keys, now):
    """keys: {'u:184': 10, 'ip:1.2.3.4': 20}. Every failure is counted per name and per address."""
    async with db.transaction():
        for key, limit in keys.items():
            row = await db.fetchrow("SELECT fails, locked_until, updated FROM login_throttle WHERE key = $1 FOR UPDATE", key)
            fails, locked, updated = (row["fails"], row["locked_until"], row["updated"]) if row else (0, 0.0, 0.0)
            fails, locked = throttle_after_failure(fails, locked, updated, now, limit)
            await db.execute(
                "INSERT INTO login_throttle (key, fails, locked_until, updated) VALUES ($1, $2, $3, $4) "
                "ON CONFLICT (key) DO UPDATE SET fails = $2, locked_until = $3, updated = $4",
                key, fails, locked, now)
        await db.execute("DELETE FROM login_throttle WHERE updated < $1 AND locked_until < $2", now - 86400, now)


async def throttle_clear(db, key):
    await db.execute("DELETE FROM login_throttle WHERE key = $1", key)


@app.post("/api/login")
async def login(request: Request, form_data: OAuth2PasswordRequestForm = Depends()):
    username = (form_data.username or "")[:64]
    password = form_data.password
    wrong = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Неверный логин (ID) или пароль",
    )
    now = time.time()
    ip = client_ip(request)
    keys = {f"u:{username}": THROTTLE_LIMITS["u"], f"ip:{ip}": THROTTLE_LIMITS["ip"]}

    async with pool.acquire() as db:
        if await throttle_is_blocked(db, list(keys), now):
            raise wrong
        if username.isdigit():
            client_id = int(username)
            client = await db.fetchrow("SELECT id FROM clients WHERE id = $1 AND password = $2", client_id, password)
            if client:
                await throttle_clear(db, f"u:{username}")
                access_token = create_access_token(data={"sub": str(client_id), "role": "client"})
                return {"access_token": access_token, "token_type": "bearer"}
        
        user = await db.fetchrow(
            "SELECT login_id FROM users WHERE login_id = $1 AND password = $2 AND role = 'admin'",
            username, password
        )
        if user:
            await throttle_clear(db, f"u:{username}")
            access_token = create_access_token(data={"sub": user["login_id"], "role": "admin"})
            return {"access_token": access_token, "token_type": "bearer"}
            
        await throttle_register_failure(db, keys, now)
        raise wrong

@app.get("/api/dashboard")
async def get_dashboard(user: dict = Depends(get_current_user)):
    online = get_online_count()
    async with pool.acquire() as db:
        if user["role"] == "admin":
            clients = await db.fetch("""
                SELECT id, password, user_tg_id, 
                       COALESCE(full_name, '') as full_name,
                       COALESCE(first_name, '') as first_name,
                       COALESCE(last_name, '') as last_name,
                       COALESCE(phone, '') as phone,
                       COALESCE(tg_username, '') as tg_username,
                       COALESCE(email, '') as email
                FROM clients ORDER BY id DESC
            """)
            orders = await db.fetch(
                "SELECT id, client_id, items, total_price, paid_amount, status, photo_id, archived, order_date, cost_price, delivery_cost, created_at FROM orders WHERE archived = FALSE AND status <> 'Ожидает оплаты' ORDER BY id DESC"
            )
            archived = await db.fetch(
                "SELECT id, client_id, items, total_price, paid_amount, status, photo_id, archived, order_date, cost_price, delivery_cost, created_at FROM orders WHERE archived = TRUE AND status <> 'Ожидает оплаты' ORDER BY id DESC"
            )
            return {
                "role": "admin",
                "online_count": online,
                "clients": [dict(c) for c in clients],
                "orders": [dict(o) for o in orders],
                "archived": [dict(o) for o in archived]
            }
        else:
            client_id = user["id"]
            client_info = await db.fetchrow("SELECT COALESCE(full_name, '') as full_name, COALESCE(first_name, '') as first_name, COALESCE(last_name, '') as last_name, COALESCE(phone, '') as phone, COALESCE(tg_username, '') as tg_username, COALESCE(email, '') as email, user_tg_id IS NOT NULL as tg_linked, COALESCE(delivery_method, '') as delivery_method, COALESCE(delivery_address, '') as delivery_address FROM clients WHERE id = $1", client_id)
            orders = await db.fetch(
                "SELECT id, client_id, items, total_price, paid_amount, status, photo_id, archived, order_date FROM orders WHERE client_id = $1 AND archived = FALSE AND status <> 'Ожидает оплаты' ORDER BY id DESC",
                client_id
            )
            archived = await db.fetch(
                "SELECT id, client_id, items, total_price, paid_amount, status, photo_id, archived, order_date FROM orders WHERE client_id = $1 AND archived = TRUE AND status <> 'Ожидает оплаты' ORDER BY id DESC",
                client_id
            )
            return {
                "role": "client",
                "client_id": client_id,
                "full_name": client_info["full_name"] if client_info else "",
                "first_name": client_info["first_name"] if client_info else "",
                "last_name": client_info["last_name"] if client_info else "",
                "phone": client_info["phone"] if client_info else "",
                "tg_username": client_info["tg_username"] if client_info else "",
                "email": client_info["email"] if client_info else "",
                "tg_linked": bool(client_info and client_info["tg_linked"]),
                "delivery_method": client_info["delivery_method"] if client_info else "",
                "delivery_address": client_info["delivery_address"] if client_info else "",
                "online_count": online,
                "orders": [dict(o) for o in orders],
                "archived": [dict(o) for o in archived]
            }

@app.put("/api/me")
async def update_my_data(body: ClientSelfUpdate, user: dict = Depends(get_current_user)):
    """The client changes their own name and contacts in the cabinet."""
    if user["role"] != "client":
        raise HTTPException(status_code=403, detail="Только для покупателей")
    try:
        v = clean_self_update(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    async with pool.acquire() as db:
        # checkout attaches orders by phone, so one number belongs to one cabinet
        taken = await db.fetchval(
            "SELECT id FROM clients WHERE id <> $1 AND phone <> '' AND right(regexp_replace(phone, '\\D', '', 'g'), 10) = right($2, 10) LIMIT 1",
            user["id"], v["phone"])
        if taken:
            raise HTTPException(status_code=400, detail="Этот телефон уже привязан к другому аккаунту. Напишите нам, если это ваш номер")
        await db.execute(
            "UPDATE clients SET first_name = $1, last_name = $2, full_name = $3, phone = $4, tg_username = $5, email = $6 WHERE id = $7",
            v["first_name"], v["last_name"], v["full_name"], v["phone"], v["tg_username"], v["email"], user["id"])
    return {"success": True, **v}


BOT_USERNAME = os.getenv("BOT_USERNAME", "funkostop_bot").strip().lstrip("@")


class LoginReminderIn(BaseModel):
    email: str = ""


LOGIN_REMINDERS = {}  # e-mail or address -> times of recent requests


def reminder_allowed(key, limit, window, now=None):
    now = now or time.time()
    recent = [t for t in LOGIN_REMINDERS.get(key, []) if now - t < window]
    if len(recent) >= limit:
        LOGIN_REMINDERS[key] = recent
        return False
    LOGIN_REMINDERS[key] = recent + [now]
    return True


@app.post("/api/login/remind")
async def login_reminder(body: LoginReminderIn, request: Request):
    """Sends the cabinet ID and password to the e-mail on file. The answer is the same whether the address is known or not."""
    email = (body.email or "").strip().lower()
    if not valid_email(email):
        raise HTTPException(status_code=400, detail="Введите почту, которую указывали при заказе")
    ip = request.client.host if request.client else ""
    answer = {"success": True, "message": "Если эта почта есть у нас, письмо с ID и паролем придёт в течение пары минут. Проверьте и «Спам»."}
    if not reminder_allowed("ip:" + ip, 5, 3600) or not reminder_allowed("mail:" + email, 1, 600):
        return answer
    async with pool.acquire() as db:
        rows = await db.fetch(
            "SELECT id, password FROM clients WHERE lower(trim(email)) = $1 AND COALESCE(password, '') <> '' ORDER BY id", email)
    if rows:
        subject, html, text = login_reminder_email([(r["id"], r["password"]) for r in rows])
        asyncio.create_task(send_client_email(email, subject, html, text))
    return answer


@app.post("/api/me/telegram-link")
async def telegram_link(user: dict = Depends(get_current_user)):
    """A link into the bot: opening it ties the client's Telegram to this cabinet, and order statuses come there."""
    if user["role"] != "client":
        raise HTTPException(status_code=403, detail="Только для покупателей")
    code = secrets.token_urlsafe(18).replace("-", "a").replace("_", "b")[:24]
    async with pool.acquire() as db:
        await db.execute("UPDATE clients SET tg_link_code = $1, tg_link_expires = now() + interval '30 minutes' WHERE id = $2", code, user["id"])
    return {"url": f"https://t.me/{BOT_USERNAME}?start=link_{code}"}


@app.post("/api/clients")
async def create_client(client: ClientCreate, admin: dict = Depends(require_admin)):
    pwd = (client.password or "").strip()
    first_name = (client.first_name or "").strip()
    last_name = (client.last_name or "").strip()
    full_name = (client.full_name or "").strip()
    if not full_name and (first_name or last_name):
        full_name = f"{first_name} {last_name}".strip()
    elif full_name and not (first_name or last_name):
        parts = full_name.split()
        first_name = parts[0] if parts else ""
        last_name = " ".join(parts[1:]) if len(parts) > 1 else ""
    phone = (client.phone or "").strip()
    tg_username = (client.tg_username or "").strip()
    email = (client.email or "").strip().lower()
    if email and not valid_email(email):
        raise HTTPException(status_code=400, detail="Некорректная почта")

    if not pwd:
        raise HTTPException(status_code=400, detail="Пароль обязателен")
    async with pool.acquire() as db:
        new_id = await db.fetchval(
            "INSERT INTO clients (password, full_name, first_name, last_name, phone, tg_username, email) VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id",
            pwd, full_name, first_name, last_name, phone, tg_username, email
        )
        return {"success": True, "id": new_id}

@app.put("/api/clients/{client_id}")
async def update_client(client_id: int, client: ClientUpdate, admin: dict = Depends(require_admin)):
    first_name = (client.first_name or "").strip()
    last_name = (client.last_name or "").strip()
    full_name = (client.full_name or "").strip()
    if not full_name and (first_name or last_name):
        full_name = f"{first_name} {last_name}".strip()
    elif full_name and not (first_name or last_name):
        parts = full_name.split()
        first_name = parts[0] if parts else ""
        last_name = " ".join(parts[1:]) if len(parts) > 1 else ""
    phone = (client.phone or "").strip()
    tg_username = (client.tg_username or "").strip()
    email = (client.email or "").strip().lower()
    if email and not valid_email(email):
        raise HTTPException(status_code=400, detail="Некорректная почта")
    pwd = (client.password or "").strip()

    async with pool.acquire() as db:
        if pwd:
            res = await db.execute(
                "UPDATE clients SET password = $1, full_name = $2, first_name = $3, last_name = $4, phone = $5, tg_username = $6, email = $7 WHERE id = $8",
                pwd, full_name, first_name, last_name, phone, tg_username, email, client_id
            )
        else:
            res = await db.execute(
                "UPDATE clients SET full_name = $1, first_name = $2, last_name = $3, phone = $4, tg_username = $5, email = $6 WHERE id = $7",
                full_name, first_name, last_name, phone, tg_username, email, client_id
            )
        if res == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Клиент не найден")
        return {"success": True}

@app.delete("/api/clients/{client_id}")
async def delete_client(client_id: int, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        res = await db.execute("DELETE FROM clients WHERE id = $1", client_id)
        if res == "DELETE 0":
            raise HTTPException(status_code=404, detail="Клиент не найден")
        return {"success": True}

@app.post("/api/orders")
async def create_order(order: OrderCreate, admin: dict = Depends(require_admin)):
    order_date = (order.order_date or "").strip()
    if not order_date:
        order_date = datetime.now().strftime("%d.%m.%Y")
        
    async with pool.acquire() as db:
        client = await db.fetchrow("SELECT id, user_tg_id FROM clients WHERE id = $1", order.client_id)
        if not client:
            raise HTTPException(status_code=404, detail="Client not found")
            
        new_id = await db.fetchval(
            "INSERT INTO orders (client_id, items, total_price, paid_amount, status, photo_id, archived, order_date, cost_price, delivery_cost) VALUES ($1, $2, $3, $4, $5, $6, FALSE, $7, $8, $9) RETURNING id",
            order.client_id, order.items, order.total_price, order.paid_amount, "Заказ принят в обработку", order.photo_id, order_date, order.cost_price, order.delivery_cost
        )
        await reconcile_order(db, new_id)
        
        # Send Telegram notification if client is linked to TG
        if client["user_tg_id"] and BOT_TOKEN:
            msg = f"🎉 **У вас новый заказ!**\n\n🆔 Заказ #{new_id}\n🛒 Позиции:\n{order.items}\n\n💰 Стоимость: {order.total_price}\n✅ Оплачено: {order.paid_amount}"
            asyncio.create_task(send_client_order_tg(client["user_tg_id"], msg, order.photo_id))

        return {"success": True, "id": new_id}

@app.put("/api/orders/{order_id}")
async def update_order(order_id: int, order: OrderUpdate, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        # Grab old status and TG ID to check if it changed
        old_data = await db.fetchrow(
            "SELECT o.status, c.user_tg_id, COALESCE(c.email, '') AS email FROM orders o JOIN clients c ON o.client_id = c.id WHERE o.id = $1",
            order_id
        )
        
        # Auto-archive when status is "Выдано"
        archived = order.status == "Выдано"
        # the order date is kept as dd.mm.yyyy; an empty value from the form never wipes the stored one
        day = F.parse_day(order.order_date)
        if day:
            order.order_date = day.strftime("%d.%m.%Y")
        else:
            order.order_date = await db.fetchval("SELECT COALESCE(order_date, '') FROM orders WHERE id = $1", order_id) or ""
        res = await db.execute(
            "UPDATE orders SET items = $1, total_price = $2, paid_amount = $3, status = $4, photo_id = $5, archived = $6, order_date = $7, cost_price = $8, delivery_cost = $9 WHERE id = $10",
            order.items, order.total_price, order.paid_amount, order.status, order.photo_id, archived, order.order_date, order.cost_price, order.delivery_cost, order_id
        )
        if res == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Order not found")
        if order.client_id:
            # the order moves to another cabinet: only an existing client can take it
            if not await db.fetchval("SELECT 1 FROM clients WHERE id = $1", order.client_id):
                raise HTTPException(status_code=400, detail=f"Кабинета #{order.client_id} нет")
            await db.execute("UPDATE orders SET client_id = $1 WHERE id = $2", order.client_id, order_id)
            
        # the month of the profit is the month the order was handed over
        if order.status == FINAL_STATUS and (not old_data or old_data["status"] != FINAL_STATUS):
            await db.execute("UPDATE orders SET completed_at = now() WHERE id = $1 AND completed_at IS NULL", order_id)
        elif order.status != FINAL_STATUS and old_data and old_data["status"] == FINAL_STATUS:
            await db.execute("UPDATE orders SET completed_at = NULL WHERE id = $1", order_id)
        await reconcile_order(db, order_id)

        # A status change reaches the client by e-mail too (when we know the address)
        if old_data and old_data["email"] and old_data["status"] != order.status and order.status != AWAITING_PAYMENT:
            subject, html, text = status_email(
                {"id": order_id, "items": order.items, "total_price": order.total_price, "paid_amount": order.paid_amount}, order.status)
            asyncio.create_task(send_client_email(old_data["email"], subject, html, text))

        # If status changed, send notification to client
        if old_data and old_data["user_tg_id"] and BOT_TOKEN and old_data["status"] != order.status:
            debt = order.total_price - order.paid_amount
            msg = f"📦 **Обновление по заказу #{order_id}**\n\n"
            msg += f"🛒 **Позиции:**\n{order.items}\n\n"
            msg += f"💵 **Общая стоимость:** {order.total_price}\n"
            msg += f"✅ **Оплачено:** {order.paid_amount}\n"
            msg += f"❗️ **Осталось доплатить:** {debt if debt > 0 else 0}\n\n"
            msg += f"🚚 **Текущий статус:**\n_{order.status}_"
            asyncio.create_task(send_client_order_tg(old_data["user_tg_id"], msg, order.photo_id))

        return {"success": True}

@app.post("/api/orders/{order_id}/archive")
async def archive_order(order_id: int, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        res = await db.execute("UPDATE orders SET archived = TRUE WHERE id = $1", order_id)
        if res == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Order not found")
        return {"success": True}

@app.post("/api/orders/{order_id}/unarchive")
async def unarchive_order(order_id: int, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        res = await db.execute("UPDATE orders SET archived = FALSE WHERE id = $1", order_id)
        if res == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Order not found")
        return {"success": True}

@app.delete("/api/orders/{order_id}")
async def delete_order(order_id: int, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        await reconcile_order(db, order_id, deleted=True, note="заказ удалён")
        await release_promo(db, order_id)
        res = await db.execute("DELETE FROM orders WHERE id = $1", order_id)
        if res == "DELETE 0":
            raise HTTPException(status_code=404, detail="Order not found")
        return {"success": True}

# --- Catalog API Routes (Public for all visitors) ---
@app.get("/api/catalog/meta")
async def get_catalog_meta():
    async with pool.acquire() as db:
        cats = await db.fetch("SELECT name FROM categories ORDER BY name ASC")
        sers = await db.fetch("SELECT name FROM series ORDER BY name ASC")
        # the strip above the catalog: series with a new or just edited product come first
        recent = await db.fetch(
            "SELECT s.name FROM series s LEFT JOIN products p ON lower(p.series) = lower(s.name) AND NOT coalesce(p.hidden, FALSE) "
            "GROUP BY s.name ORDER BY max(coalesce(p.updated_at, p.created_at::timestamptz)) DESC NULLS LAST, s.name ASC")
        return {
            "categories": [r["name"] for r in cats],
            "series": [r["name"] for r in sers],
            "series_recent": [r["name"] for r in recent],
        }

PRODUCT_COLUMNS = ("id, name, figure_number, price, discount_percent, final_price, category, series, packs_count, "
                   "photo_id, in_stock, badge, description, stock_qty, hidden, link_key, created_at, "
                   "max_per_client, COALESCE(no_promo, FALSE) AS no_promo, COALESCE(full_prepay, FALSE) AS full_prepay")


@app.get("/api/catalog")
async def get_catalog(request: Request):
    is_admin = request_is_admin(request)
    async with pool.acquire() as db:
        products = await db.fetch(f"SELECT {PRODUCT_COLUMNS} FROM products ORDER BY id DESC")
        return {"products": public_catalog([dict(p) for p in products], is_admin)}


@app.get("/api/catalog/{product_id}")
async def get_one_product(product_id: int, request: Request, k: str = ""):
    """A single product by id; a hidden one answers 404 unless the caller is admin or holds its link key."""
    is_admin = request_is_admin(request)
    async with pool.acquire() as db:
        row = await db.fetchrow(f"SELECT {PRODUCT_COLUMNS} FROM products WHERE id = $1", product_id)
    if not row or not product_visible(dict(row), is_admin, k):
        raise HTTPException(status_code=404, detail="Product not found")
    return product_payload(dict(row), is_admin)


@app.post("/api/catalog")
async def create_product(product: ProductCreate, admin: dict = Depends(require_admin)):
    cat = product.category.strip()
    ser = product.series.strip()
    badge = (product.badge or "").strip().upper()
    
    final_price = product.final_price
    discount = product.discount_percent
    if final_price <= 0 and product.price > 0:
        final_price = max(0, round(product.price * (100 - discount) / 100))
    elif discount <= 0 and product.price > 0 and final_price > 0 and final_price < product.price:
        discount = round((product.price - final_price) * 100 / product.price)

    async with pool.acquire() as db:
        if cat:
            await db.execute("INSERT INTO categories (name) VALUES ($1) ON CONFLICT (name) DO NOTHING", cat)
        if ser:
            await db.execute("INSERT INTO series (name) VALUES ($1) ON CONFLICT (name) DO NOTHING", ser)
            
        new_id = await db.fetchval(
            """INSERT INTO products 
               (name, figure_number, price, discount_percent, final_price, category, series, packs_count, photo_id, in_stock, badge, description, stock_qty, hidden, link_key) 
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15) RETURNING id""",
            product.name.strip(), product.figure_number.strip(), product.price, discount, final_price,
            cat, ser, product.packs_count, product.photo_id.strip(), product.in_stock, badge, product.description.strip(), product.stock_qty, product.hidden, make_link_key()
        )
        await save_product_finance(db, new_id, product)
        return {"success": True, "id": new_id}

PRODUCT_FINANCE_FIELDS = ("purchase_usd", "planned_shipping_rub", "purchase_source", "product_kind")


def product_finance_values(product):
    """The private purchase fields the admin form actually sent, cleaned. Fields it did not send stay untouched."""
    sent = getattr(product, "model_fields_set", set())
    out = {}
    for f in PRODUCT_FINANCE_FIELDS:
        if f not in sent:
            continue
        v = getattr(product, f)
        if f == "purchase_usd":
            v = round(float(v), 2) if v is not None and float(v) > 0 else None
        elif f == "planned_shipping_rub":
            v = int(v) if v is not None and int(v) > 0 else None
        else:
            v = (v or "").strip()[:100]
        out[f] = v
    return out


def product_rule_values(product):
    """The sale rules the admin form sent: a limit per cabinet (empty or 0 = none), no promo codes, full prepayment."""
    sent = getattr(product, "model_fields_set", set())
    out = {}
    if "max_per_client" in sent:
        v = product.max_per_client
        out["max_per_client"] = int(v) if v is not None and int(v) > 0 else None
    for f in ("no_promo", "full_prepay"):
        if f in sent:
            out[f] = bool(getattr(product, f))
    return out


async def save_product_finance(db, product_id, product):
    vals = {**product_finance_values(product), **product_rule_values(product)}
    if not vals:
        return
    sets = ", ".join(f"{k} = ${i}" for i, k in enumerate(vals, start=1))
    await db.execute(f"UPDATE products SET {sets} WHERE id = ${len(vals) + 1}", *vals.values(), product_id)


@app.put("/api/catalog/{product_id}")
async def update_product(product_id: int, product: ProductUpdate, admin: dict = Depends(require_admin)):
    cat = product.category.strip()
    ser = product.series.strip()
    badge = (product.badge or "").strip().upper()

    final_price = product.final_price
    discount = product.discount_percent
    if final_price <= 0 and product.price > 0:
        final_price = max(0, round(product.price * (100 - discount) / 100))
    elif discount <= 0 and product.price > 0 and final_price > 0 and final_price < product.price:
        discount = round((product.price - final_price) * 100 / product.price)

    async with pool.acquire() as db:
        if cat:
            await db.execute("INSERT INTO categories (name) VALUES ($1) ON CONFLICT (name) DO NOTHING", cat)
        if ser:
            await db.execute("INSERT INTO series (name) VALUES ($1) ON CONFLICT (name) DO NOTHING", ser)

        res = await db.execute(
            """UPDATE products 
               SET name = $1, figure_number = $2, price = $3, discount_percent = $4, final_price = $5,
                   category = $6, series = $7, packs_count = $8, photo_id = $9, in_stock = $10, badge = $11, description = $12, stock_qty = $13, hidden = $14, link_key = COALESCE(NULLIF(link_key, ''), $15) , updated_at = now()
               WHERE id = $16""",
            product.name.strip(), product.figure_number.strip(), product.price, discount, final_price,
            cat, ser, product.packs_count, product.photo_id.strip(), product.in_stock, badge, product.description.strip(), product.stock_qty, product.hidden, make_link_key(), product_id
        )
        if res == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Product not found")
        await save_product_finance(db, product_id, product)
        return {"success": True}

@app.delete("/api/catalog/{product_id}")
async def delete_product(product_id: int, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        res = await db.execute("DELETE FROM products WHERE id = $1", product_id)
        if res == "DELETE 0":
            raise HTTPException(status_code=404, detail="Product not found")
        return {"success": True}

@app.post("/api/catalog/categories")
async def add_category(data: dict, admin: dict = Depends(require_admin)):
    name = (data.get("name") or "").strip()
    if not name: raise HTTPException(status_code=400, detail="Name required")
    async with pool.acquire() as db:
        await db.execute("INSERT INTO categories (name) VALUES ($1) ON CONFLICT (name) DO NOTHING", name)
        return {"success": True}

@app.delete("/api/catalog/categories/{cat_name}")
async def delete_category(cat_name: str, admin: dict = Depends(require_admin)):
    clean_name = cat_name.strip()
    async with pool.acquire() as db:
        await db.execute("DELETE FROM categories WHERE LOWER(TRIM(name)) = LOWER(TRIM($1))", clean_name)
        return {"success": True}

@app.post("/api/catalog/series")
async def add_series(data: dict, admin: dict = Depends(require_admin)):
    name = (data.get("name") or "").strip()
    if not name: raise HTTPException(status_code=400, detail="Name required")
    async with pool.acquire() as db:
        await db.execute("INSERT INTO series (name) VALUES ($1) ON CONFLICT (name) DO NOTHING", name)
        return {"success": True}

@app.delete("/api/catalog/series/{ser_name}")
async def delete_series(ser_name: str, admin: dict = Depends(require_admin)):
    clean_name = ser_name.strip()
    async with pool.acquire() as db:
        await db.execute("DELETE FROM series WHERE LOWER(TRIM(name)) = LOWER(TRIM($1))", clean_name)
        return {"success": True}

@app.post("/api/catalog/{product_id}/create_order")
async def create_order_from_product(product_id: int, order_data: QuickOrderCreate, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        product = await db.fetchrow("SELECT * FROM products WHERE id = $1", product_id)
        if not product:
            raise HTTPException(status_code=404, detail="Product not found")

        client = await db.fetchrow("SELECT id, user_tg_id FROM clients WHERE id = $1", order_data.client_id)
        if not client:
            raise HTTPException(status_code=404, detail="Client not found")

        item_title = product["name"]
        if product["figure_number"]:
            item_title = f"{product['figure_number']} - {item_title}"

        order_price = product["final_price"] if product["final_price"] > 0 else product["price"]
        order_date = datetime.now().strftime("%d.%m.%Y")

        snap = await order_snapshot(db, {product_id: 1}, {product_id: dict(product)})
        new_order_id = await db.fetchval(
            """INSERT INTO orders (client_id, items, total_price, paid_amount, status, photo_id, archived, order_date, cost_price, delivery_cost,
                                  planned_purchase_cost, planned_shipping, purchase_usd, fx_rate, product_kind)
               VALUES ($1, $2, $3, $4, $5, $6, FALSE, $7, 0, 0, $8, $9, $10, $11, $12) RETURNING id""",
            order_data.client_id, item_title, order_price, order_data.paid_amount, "Заказ принят в обработку", first_photo_id(product["photo_id"]), order_date,
            snap["planned_purchase_cost"], snap["planned_shipping"], snap["purchase_usd"], snap["fx_rate"], snap["product_kind"]
        )
        await reconcile_order(db, new_order_id)

        # Telegram notification
        if client["user_tg_id"] and BOT_TOKEN:
            try:
                msg = f"🎉 **У вас новый заказ!**\n\n🆔 Заказ #{new_order_id}\n🛒 Позиции:\n{item_title}\n\n💰 Стоимость: {order_price} ₽\n✅ Оплачено: {order_data.paid_amount} ₽"
                async with httpx.AsyncClient(headers=RELAY_HEADERS) as http_client:
                    if first_photo_id(product["photo_id"]):
                        await http_client.post(
                            f"{TELEGRAM_API}/bot{BOT_TOKEN}/sendPhoto",
                            data={"chat_id": client["user_tg_id"], "photo": first_photo_id(product["photo_id"]), "caption": msg, "parse_mode": "Markdown"}
                        )
                    else:
                        await http_client.post(
                            f"{TELEGRAM_API}/bot{BOT_TOKEN}/sendMessage",
                            json={"chat_id": client["user_tg_id"], "text": msg, "parse_mode": "Markdown"}
                        )
            except Exception as e:
                print(f"Error sending TG notification: {e}")

        return {"success": True, "id": new_order_id}

@app.post("/api/checkout")
async def process_checkout(req: Request, checkout: CheckoutRequest):
    if not checkout.items:
        raise HTTPException(status_code=400, detail="Корзина пуста")
    first_name = (checkout.first_name or "").strip()
    last_name = (checkout.last_name or "").strip()
    if first_name or last_name:
        name = f"{first_name} {last_name}".strip()
    else:
        name = (checkout.customer_name or "").strip()
        parts = name.split()
        first_name = parts[0] if parts else ""
        last_name = " ".join(parts[1:]) if len(parts) > 1 else ""

    phone = normalize_phone(checkout.phone)
    telegram = (checkout.telegram or "").strip()
    email = (checkout.email or "").strip().lower()
    if not phone:
        raise HTTPException(status_code=400, detail="Укажите настоящий номер телефона с кодом страны, например +7 999 123-45-67 или +375 29 123-45-67")

    if (not first_name and not name) or not phone or not telegram:
        raise HTTPException(status_code=400, detail="Имя, телефон и Telegram обязательны для оформления")
    if not delivery_address_ok(checkout.delivery_method, checkout.comment):
        raise HTTPException(status_code=400, detail="Укажите город и пункт выдачи")
    if not valid_email(email):
        raise HTTPException(status_code=400, detail="Укажите корректную электронную почту")

    # Calculate total price & item list from OUR data, never from what the browser sent
    wanted_ids = sorted({it.id for it in checkout.items})
    async with pool.acquire() as price_db:
        rows = await price_db.fetch(
            "SELECT id, name, figure_number, price, final_price, photo_id, purchase_usd, planned_shipping_rub, product_kind, "
            "max_per_client, COALESCE(no_promo, FALSE) AS no_promo, COALESCE(full_prepay, FALSE) AS full_prepay "
            "FROM products WHERE id = ANY($1::int[])",
            wanted_ids,
        )
    try:
        total_price, item_lines, first_photo = price_cart(checkout.items, {r["id"]: dict(r) for r in rows})
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    items_text = "\n".join(item_lines)
    rules = {r["id"]: dict(r) for r in rows}
    full_prepay_names = [rules[pid]["name"] for pid in wanted_ids if rules.get(pid, {}).get("full_prepay")]
    if full_prepay_names and checkout.payment_type != "100%":
        raise HTTPException(status_code=409, detail=f"«{full_prepay_names[0]}» оформляется только по 100% предоплате")
    # promo codes count only the goods they are allowed for
    qty_by_pid = aggregate_cart_qty(checkout.items)
    promo_goods = sum(unit_price(rules[pid]) * q for pid, q in qty_by_pid.items() if pid in rules and not rules[pid]["no_promo"])
    promo_code = normalize_promo(checkout.promo_code)
    promo_discount = 0
    promo_all = False
    if promo_code:
        async with pool.acquire() as promo_db:
            promo_all = bool(await promo_db.fetchval("SELECT all_products FROM site_promos WHERE code = $1", promo_code))
        if promo_all:
            promo_goods = sum(unit_price(rules[pid]) * q for pid, q in qty_by_pid.items() if pid in rules)
        if promo_goods <= 0:
            raise HTTPException(status_code=409, detail="Промокоды не действуют на товары в корзине")
        async with pool.acquire() as promo_db:
            amount, message = await lookup_site_promo(promo_db, promo_code, promo_goods)
        if amount is None:
            raise HTTPException(status_code=409, detail=message)
        total_price -= amount
        promo_discount = amount
    paid_amount = round(total_price * 0.5) if checkout.payment_type == "50%" else total_price
    order_date = datetime.now().strftime("%d.%m.%Y")

    # Check if user is logged in
    auth_header = req.headers.get("Authorization")
    client_id = None
    generated_pwd = None
    new_token = None

    if auth_header and auth_header.startswith("Bearer "):
        raw_token = auth_header.split(" ")[1]
        try:
            payload = jwt.decode(raw_token, SECRET_KEY, algorithms=[ALGORITHM])
            if payload.get("role") == "client" and payload.get("sub"):
                client_id = int(payload["sub"])
        except Exception:
            client_id = None

    logged_in = bool(client_id)
    is_new_client = False
    async with pool.acquire() as db:
        # one buyer pressing "Оформить" twice at the same moment: the second checkout waits for the first, then finds
        # the same cabinet and its order. Without it both created a cabinet and both passed the per-cabinet limit.
        buyer_key = re.sub(r"\D", "", phone)[-10:]
        await db.execute("SELECT pg_advisory_lock(7301, hashtext($1))", buyer_key)
        try:
            if not client_id:
                existing_client = await db.fetchrow(
                    "SELECT id, password FROM clients WHERE (phone != '' AND right(regexp_replace(phone, '\\D', '', 'g'), 10) = right($1, 10)) OR (full_name != '' AND full_name = $2) LIMIT 1",
                    phone, name
                )
                if existing_client:
                    # A guest who typed someone's phone or name is not proof of identity: the order joins that
                    # cabinet, but neither the password nor a login token is handed out.
                    client_id = existing_client["id"]
                else:
                    is_new_client = True
                    generated_pwd = str(100000 + secrets.randbelow(900000))
                    client_id = await db.fetchval(
                        "INSERT INTO clients (password, full_name, first_name, last_name, phone, tg_username, email, marketing_consent) VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING id",
                        generated_pwd, name, first_name, last_name, phone, telegram, email, checkout.marketing_consent
                    )
                if is_new_client:
                    new_token = create_access_token(data={"sub": str(client_id), "role": "client"})
            else:
                await db.execute(
                    """UPDATE clients 
                       SET full_name = COALESCE(NULLIF(full_name, ''), $1),
                           first_name = COALESCE(NULLIF(first_name, ''), $2),
                           last_name = COALESCE(NULLIF(last_name, ''), $3),
                           phone = COALESCE(NULLIF(phone, ''), $4),
                           tg_username = COALESCE(NULLIF(tg_username, ''), $5),
                           email = COALESCE(NULLIF(email, ''), $6),
                           marketing_consent = COALESCE(marketing_consent, FALSE) OR $7
                       WHERE id = $8""",
                    name, first_name, last_name, phone, telegram, email, checkout.marketing_consent, client_id
                )

            # the cabinet remembers the delivery choice (not when a guest only typed somebody's phone)
            if logged_in or is_new_client:
                await db.execute("UPDATE clients SET delivery_method = $1, delivery_address = $2 WHERE id = $3",
                                 (checkout.delivery_method or "")[:100], (checkout.comment or "").strip()[:300], client_id)

            # a product limited per cabinet: paid orders and fresh unpaid ones of this cabinet count
            for pid, qty in qty_by_pid.items():
                limit = rules.get(pid, {}).get("max_per_client")
                if not limit:
                    continue
                already = await db.fetchval(
                    "SELECT count(*) FROM orders WHERE client_id = $1 AND product_id = $2 "
                    "AND (payment_status = 'paid' OR (payment_status = 'pending' AND created_at > now() - interval '1 hour'))",
                    client_id, pid)
                if already + qty > limit:
                    left = max(0, limit - already)
                    more = f"можно ещё {left} шт." if left else "вы уже оформили максимум"
                    raise HTTPException(status_code=409, detail=f"«{rules[pid]['name']}»: не больше {limit} шт. на один аккаунт, {more}")

            # Reserve limited stock atomically; a failed UPDATE means not enough left. The transaction rolls
            # back earlier reservations of this same request when we raise.
            reserved = []
            async with db.transaction():
                for pid, qty in aggregate_cart_qty(checkout.items).items():
                    got = await db.fetchrow(
                        "UPDATE products SET stock_qty = stock_qty - $1 WHERE id = $2 AND stock_qty IS NOT NULL AND stock_qty >= $1 RETURNING name",
                        qty, pid)
                    if got:
                        reserved.append((pid, qty))
                        continue
                    row = await db.fetchrow("SELECT name, stock_qty FROM products WHERE id = $1", pid)
                    if row and row["stock_qty"] is not None:
                        left = row["stock_qty"]
                        msg = f"«{row['name']}» распродан" if left <= 0 else f"«{row['name']}»: осталось только {left} шт."
                        raise HTTPException(status_code=409, detail=msg)

            # the code is taken before the order exists; the row lock keeps two checkouts from taking its last use
            promo_use_id = None
            if promo_code:
                async with db.transaction():
                    promo = await db.fetchrow("SELECT max_uses FROM site_promos WHERE code = $1 AND active FOR UPDATE", promo_code)
                    taken = await db.fetchval("SELECT count(*) FROM site_promo_uses WHERE code = $1", promo_code)
                    if promo and not (promo["max_uses"] and taken >= promo["max_uses"]):
                        promo_use_id = await db.fetchval(
                            "INSERT INTO site_promo_uses (code, amount, client_id) VALUES ($1, $2, $3) RETURNING id",
                            promo_code, promo_discount, client_id)
                if not promo_use_id:
                    await restore_stock(db, reserved)
                    raise HTTPException(status_code=409, detail="Промокод закончился")

            status_text = AWAITING_PAYMENT
            products_map = {r["id"]: dict(r) for r in rows}
            lines = checkout_lines(checkout.items, products_map)
            shares = split_discount([0 if rules[ln["pid"]]["no_promo"] and not promo_all else ln["total"] for ln in lines], promo_discount)
            reserved_by_pid = dict(reserved)
            checkout_note = f"📦 Доставка: {checkout.delivery_method or 'Не указан'}"
            if checkout.comment:
                checkout_note += f"\n💬 Комментарий: {checkout.comment}"
            if promo_code:
                checkout_note += f"\n🏷 Промокод {promo_code}: −{promo_discount} ₽"
            order_ids = []
            paid_amount = 0
            try:
                for ln, share in zip(lines, shares):
                    line_total = ln["total"] - share
                    line_paid = round(line_total * 0.5) if checkout.payment_type == "50%" else line_total
                    paid_amount += line_paid
                    snap = await order_snapshot(db, {ln["pid"]: ln["qty"]}, products_map)
                    stock = [(ln["pid"], ln["qty"])] if ln["pid"] in reserved_by_pid else []
                    new_id = await db.fetchval(
                        """INSERT INTO orders
                           (client_id, items, total_price, paid_amount, status, photo_id, archived, order_date, cost_price, delivery_cost, customer_name, customer_phone, customer_tg, payment_type, payment_status, stock_items, checkout_note,
                            planned_purchase_cost, planned_shipping, purchase_usd, fx_rate, product_kind, promo_code, promo_discount, product_id)
                           VALUES ($1, $2, $3, $4, $5, $6, FALSE, $7, 0, 0, $8, $9, $10, $11, 'pending', $12, $13, $14, $15, $16, $17, $18, $19, $20, $21) RETURNING id""",
                        client_id, ln["text"], line_total, line_paid, status_text, ln["photo"], order_date,
                        name, phone, telegram, checkout.payment_type, dump_stock_items(stock) if stock else "", checkout_note,
                        snap["planned_purchase_cost"], snap["planned_shipping"], snap["purchase_usd"], snap["fx_rate"], snap["product_kind"],
                        promo_code if share else "", share, ln["pid"]
                    )
                    order_ids.append(new_id)
                order_id = order_ids[0]
                if len(order_ids) > 1:
                    checkout_note += f"\n🧾 Одна покупка: заказы {orders_label(order_ids)}"
                await db.execute("UPDATE orders SET group_id = $1, checkout_note = $2 WHERE id = ANY($3::int[])", order_id, checkout_note, order_ids)
            except Exception:
                if order_ids:
                    await db.execute("DELETE FROM orders WHERE id = ANY($1::int[])", order_ids)
                await restore_stock(db, reserved)
                if promo_use_id:
                    await db.execute("DELETE FROM site_promo_uses WHERE id = $1", promo_use_id)
                raise
        finally:
            await db.execute("SELECT pg_advisory_unlock(7301, hashtext($1))", buyer_key)
        if promo_use_id:
            await db.execute("UPDATE site_promo_uses SET order_id = $1 WHERE id = $2", order_id, promo_use_id)
        total_price = sum(ln["total"] for ln in lines) - promo_discount

        payment_url = None
        if TBANK_TERMINAL_KEY and TBANK_PASSWORD:
            try:
                amount_kopecks = paid_amount * 100
                desc = f"Заказ {orders_label(order_ids)} на funkostop.org"
                tbank_resp = await tbank_init_payment(amount_kopecks, order_id, desc)
                if tbank_resp.get("Success"):
                    payment_url = tbank_resp.get("PaymentURL")
                    tbank_pid = str(tbank_resp.get("PaymentId", ""))
                    await db.execute("UPDATE orders SET tbank_payment_id = $1 WHERE id = ANY($2::int[])", tbank_pid, order_ids)
                else:
                    print(f"T-Bank Init error: {tbank_resp}")
            except Exception as e:
                print(f"T-Bank Init exception: {e}")

        if promo_use_id and not payment_url:
            await db.execute("UPDATE site_promo_uses SET used = TRUE WHERE id = $1", promo_use_id)

        # With an online payment the admins hear about the order only when it is paid (see the T-Bank webhook);
        # without a payment link the order stands as it is and the manager must be told now.
        if BOT_TOKEN and ADMIN_IDS and not payment_url:
            try:
                items_text = "\n".join(ln["text"] for ln in lines)
                admin_msg = (
                    f"{new_order_title(orders_label(order_ids).lstrip('#'), False)}\n\n"
                    f"👤 Клиент #{client_id}: {name}\n"
                    f"📞 Телефон: {phone}\n"
                    f"✈️ Telegram: {telegram}\n"
                    f"✉️ Почта: {email}{' (согласен на рассылку)' if checkout.marketing_consent else ''}\n"
                    f"📦 Доставка: {checkout.delivery_method or 'Не указан'}\n\n"
                    f"🛒 **Позиции:**\n{items_text}\n\n"
                    f"💰 Сумма: {total_price} ₽\n"
                    f"💳 К оплате: {paid_amount} ₽ ({checkout.payment_type})\n"
                    f"⚠️ Без онлайн-оплаты: свяжитесь с клиентом\n"
                )
                if checkout.comment:
                    admin_msg += f"💬 Комментарий: {checkout.comment}\n"
                await notify_admins(admin_msg)
            except Exception as e:
                print(f"Error sending TG admin order alert: {e}")

        return {
            "success": True,
            "order_id": order_id,
            "order_ids": order_ids,
            "client_id": client_id,
            "password": generated_pwd,
            "token": new_token,
            "is_new_client": is_new_client,
            "total_price": total_price,
            "paid_amount": paid_amount,
            "payment_type": checkout.payment_type,
            "payment_url": payment_url
        }

# --- T-Bank Payment Notification Webhook ---
@app.post("/api/tbank/notification")
async def tbank_notification(req: Request):
    data = await req.json()
    received_token = data.get("Token", "")
    check_params = {k: v for k, v in data.items() if k != "Token"}
    expected_token = tbank_generate_token(check_params)
    if received_token != expected_token:
        return Response(content="INVALID_TOKEN", status_code=400)

    tbank_status = data.get("Status", "")
    order_id_str = data.get("OrderId", "")
    payment_id = str(data.get("PaymentId", ""))

    if not order_id_str:
        return Response(content="OK")

    if order_id_str.startswith("d"):
        return await extra_payment_notification(order_id_str, tbank_status, payment_id)

    try:
        oid = int(order_id_str)
    except ValueError:
        return Response(content="OK")

    async with pool.acquire() as db:
        group = await db.fetch(
            "SELECT id, status, client_id, items, total_price, paid_amount, customer_name, customer_phone, customer_tg, payment_type, checkout_note, photo_id "
            "FROM orders WHERE id = $1 OR group_id = $1 ORDER BY id", oid)
        if not group:
            if tbank_status == "CONFIRMED":
                await notify_admins(f"⚠️ **Пришла оплата по заказу #{oid}, но заказа нет** (удалён как неоплаченный?)\n"
                                    f"Платёж Т-Банка {payment_id}: проверьте и верните деньги или создайте заказ вручную.")
            return Response(content="OK")

        if tbank_status == "CONFIRMED":
            # T-Bank repeats notifications: only the first CONFIRMED moves the orders and alerts the admins
            newly = [r["id"] for r in await db.fetch(
                "UPDATE orders SET payment_status = 'paid', status = 'Заказ принят в обработку', tbank_payment_id = $1 "
                "WHERE (id = $2 OR group_id = $2) AND payment_status <> 'paid' RETURNING id",
                payment_id, oid)]
            if newly:
                purchase = combine_orders(group)
                who = await db.fetchrow("SELECT email, password FROM clients WHERE id = $1", purchase["client_id"])
                email = who["email"] if who else None
                await notify_admins(paid_alert_text(purchase, purchase["client_id"], email, purchase["checkout_note"]))
                login = (purchase["client_id"], who["password"]) if who and who["password"] else None
                asyncio.create_task(send_order_email(email, purchase, purchase["checkout_note"], login))
                tg_id = await db.fetchval("SELECT user_tg_id FROM clients WHERE id = $1", purchase["client_id"])
                if tg_id:
                    asyncio.create_task(notify_client_tg(tg_id, f"✅ Оплата получена: заказ #{purchase['id']} принят в работу.\nСтатус будет приходить сюда и виден в личном кабинете на funkostop.org"))
                for order_row in group:
                    await reconcile_order(db, order_row["id"], note="оплата Т-Банк")
                    await db.execute("UPDATE promo_redemptions SET used = TRUE WHERE order_id = $1", order_row["id"])
                    await db.execute("UPDATE site_promo_uses SET used = TRUE WHERE order_id = $1", order_row["id"])
        elif tbank_status in ("REJECTED", "CANCELED", "DEADLINE_EXPIRED", "AUTH_FAIL"):
            for order_row in group:
                await db.execute("UPDATE orders SET payment_status = 'failed' WHERE id = $1 AND payment_status <> 'paid'", order_row["id"])
                given_back = await db.fetchval(
                    "UPDATE orders SET stock_items = '' WHERE id = $1 AND stock_items <> '' AND payment_status <> 'paid' RETURNING stock_items",
                    order_row["id"])
                if given_back:
                    await restore_stock(db, parse_stock_items(given_back))
                await release_promo(db, order_row["id"])

    return Response(content="OK")


async def send_client_order_tg(chat_id, text, photo_id=""):
    """Order news in the client's Telegram. Product photos are mostly stored as Telegram documents (ids 'BQAC...'),
    which sendPhoto refuses, and then the whole message used to be lost: the photo goes as an uploaded JPEG, and when
    anything fails the client still gets the text (without Markdown if the items break it)."""
    base = f"{TELEGRAM_API}/bot{BOT_TOKEN}"
    plain = text.replace("**", "").replace("_", "")
    try:
        async with httpx.AsyncClient(verify=SSL_VERIFY, headers=RELAY_HEADERS, timeout=60) as client:
            if photo_id and len(text) <= 1000:
                try:
                    jpeg = await asyncio.to_thread(webp_to_mail_jpeg, await telegram_photo_bytes(photo_id), 800)
                    for caption, mode in ((text, {"parse_mode": "Markdown"}), (plain, {})):
                        r = await client.post(f"{base}/sendPhoto", data={"chat_id": str(chat_id), "caption": caption, **mode},
                                              files={"photo": ("order.jpg", jpeg, "image/jpeg")})
                        if r.status_code == 200 and r.json().get("ok"):
                            return True
                        print(f"client Telegram photo refused: {r.text[:200]}")
                except Exception as exc:
                    print(f"client Telegram photo failed: {exc!r}")
            for payload in ({"text": text, "parse_mode": "Markdown"}, {"text": plain}):
                r = await client.post(f"{base}/sendMessage", json={"chat_id": chat_id, **payload})
                if r.status_code == 200 and r.json().get("ok"):
                    return True
                print(f"client Telegram message refused: {r.text[:200]}")
    except Exception as exc:
        print(f"client Telegram message failed: {exc!r}")
    return False


async def notify_client_tg(chat_id, text):
    """Best effort: a client who blocked the bot must not break anything."""
    try:
        async with httpx.AsyncClient(verify=SSL_VERIFY, headers=RELAY_HEADERS, timeout=15) as client:
            await client.post(f"{TELEGRAM_API}/bot{BOT_TOKEN}/sendMessage", json={"chat_id": chat_id, "text": text})
    except Exception as exc:
        print(f"client Telegram message failed: {exc!r}")


async def extra_payment_notification(order_id_str, tbank_status, payment_id):
    """A client paid (or failed to pay) the rest of some orders from the cabinet."""
    try:
        xid = int(order_id_str[1:])
    except ValueError:
        return Response(content="OK")
    async with pool.acquire() as db:
        if tbank_status == "CONFIRMED":
            row = await db.fetchrow(
                "UPDATE extra_payments SET status = 'paid', paid_at = now(), tbank_payment_id = $1 "
                "WHERE id = $2 AND status <> 'paid' RETURNING client_id, order_ids, amounts, amount", payment_id, xid)
            if row:
                for oid, part in zip(row["order_ids"], row["amounts"]):
                    await db.execute(
                        "UPDATE orders SET paid_amount = LEAST(total_price, COALESCE(paid_amount, 0) + $1) WHERE id = $2 AND client_id = $3",
                        part, oid, row["client_id"])
                    await reconcile_order(db, oid, note="доплата Т-Банк")
                await notify_admins(f"💳 **Доплата {row['amount']} ₽** от клиента #{row['client_id']}\n"
                                    f"Заказы: {orders_label(row['order_ids'])} — теперь оплачены полностью")
        elif tbank_status in ("REJECTED", "CANCELED", "DEADLINE_EXPIRED", "AUTH_FAIL"):
            await db.execute("UPDATE extra_payments SET status = 'failed' WHERE id = $1 AND status = 'pending'", xid)
    return Response(content="OK")


class PayRestIn(BaseModel):
    order_ids: list[int]


def rest_to_pay(order):
    """What is left to pay for an order the client may pay the rest of from the cabinet; 0 when nothing is."""
    if order["archived"] or order["status"] == AWAITING_PAYMENT:
        return 0
    return max(0, int(order["total_price"] or 0) - int(order["paid_amount"] or 0))


@app.post("/api/me/pay-rest")
async def pay_rest(body: PayRestIn, user: dict = Depends(get_current_user)):
    if user["role"] != "client":
        raise HTTPException(status_code=403, detail="Только для покупателей")
    ids = sorted(set(body.order_ids))[:50]
    if not ids:
        raise HTTPException(status_code=400, detail="Выберите заказы")
    if not (TBANK_TERMINAL_KEY and TBANK_PASSWORD):
        raise HTTPException(status_code=503, detail="Онлайн-оплата сейчас недоступна, напишите менеджеру")
    async with pool.acquire() as db:
        rows = await db.fetch(
            "SELECT id, total_price, paid_amount, status, archived "
            "FROM orders WHERE client_id = $1 AND id = ANY($2::int[]) ORDER BY id",
            user["id"], ids)
        payable = [(r["id"], rest_to_pay(r)) for r in rows if rest_to_pay(r) > 0]
        if len(payable) != len(ids):
            raise HTTPException(status_code=400, detail="Часть заказов уже оплачена полностью. Обновите страницу")
        amount = sum(a for _, a in payable)
        xid = await db.fetchval(
            "INSERT INTO extra_payments (client_id, order_ids, amounts, amount) VALUES ($1, $2, $3, $4) RETURNING id",
            user["id"], [i for i, _ in payable], [a for _, a in payable], amount)
        try:
            resp = await tbank_init_payment(amount * 100, f"d{xid}", f"Доплата по заказам {orders_label(ids)} на funkostop.org")
        except Exception as exc:
            print(f"T-Bank Init for the rest failed: {exc!r}")
            resp = {}
        if not resp.get("Success"):
            await db.execute("UPDATE extra_payments SET status = 'failed' WHERE id = $1", xid)
            raise HTTPException(status_code=502, detail="Банк не ответил, попробуйте через минуту")
        await db.execute("UPDATE extra_payments SET tbank_payment_id = $1 WHERE id = $2", str(resp.get("PaymentId", "")), xid)
    return {"payment_url": resp.get("PaymentURL"), "amount": amount}


@app.get("/api/payment-status/{order_id}")
async def get_payment_status(order_id: int):
    async with pool.acquire() as db:
        row = await db.fetchrow("SELECT payment_status FROM orders WHERE id = $1", order_id)
        if not row:
            raise HTTPException(status_code=404, detail="Order not found")
        return {"status": row["payment_status"]}

PURCHASE_COLS = ("title", "description", "amount", "purchase_date", "track", "kind", "expected_date", "shop", "delivered", "order_number", "email")
PROMO_COLS = ("code", "value", "value_kind", "site", "conditions", "used")


def _valid(fn, payload):
    try:
        return fn(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/purchases")
async def list_purchases(admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        rows = await db.fetch("SELECT id, " + ", ".join(PURCHASE_COLS) + " FROM purchases ORDER BY id DESC")
        return {"items": [dict(r) for r in rows]}


@app.post("/api/purchases")
async def create_purchase(p: PurchaseIn, admin: dict = Depends(require_admin)):
    v = _valid(clean_purchase, p)
    async with pool.acquire() as db:
        new_id = await db.fetchval(
            "INSERT INTO purchases (title, description, amount, purchase_date, track, kind, expected_date, shop, delivered, order_number, email) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) RETURNING id",
            *[v[c] for c in PURCHASE_COLS])
        return {"success": True, "id": new_id}


@app.put("/api/purchases/{item_id}")
async def update_purchase(item_id: int, p: PurchaseIn, admin: dict = Depends(require_admin)):
    v = _valid(clean_purchase, p)
    async with pool.acquire() as db:
        res = await db.execute(
            "UPDATE purchases SET title = $1, description = $2, amount = $3, purchase_date = $4, track = $5, kind = $6, "
            "expected_date = $7, shop = $8, delivered = $9, order_number = $10, email = $11 WHERE id = $12",
            *[v[c] for c in PURCHASE_COLS], item_id)
        if res == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Не найдено")
        return {"success": True}


@app.delete("/api/purchases/{item_id}")
async def delete_purchase(item_id: int, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        if await db.execute("DELETE FROM purchases WHERE id = $1", item_id) == "DELETE 0":
            raise HTTPException(status_code=404, detail="Не найдено")
        return {"success": True}


@app.get("/api/promocodes")
async def list_promocodes(admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        rows = await db.fetch("SELECT id, " + ", ".join(PROMO_COLS) + " FROM promo_codes ORDER BY id DESC")
        return {"items": [dict(r) for r in rows]}


@app.post("/api/promocodes")
async def create_promocode(p: PromoCodeIn, admin: dict = Depends(require_admin)):
    v = _valid(clean_promo, p)
    async with pool.acquire() as db:
        new_id = await db.fetchval(
            "INSERT INTO promo_codes (code, value, value_kind, site, conditions, used) VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
            *[v[c] for c in PROMO_COLS])
        return {"success": True, "id": new_id}


@app.put("/api/promocodes/{item_id}")
async def update_promocode(item_id: int, p: PromoCodeIn, admin: dict = Depends(require_admin)):
    v = _valid(clean_promo, p)
    async with pool.acquire() as db:
        res = await db.execute(
            "UPDATE promo_codes SET code = $1, value = $2, value_kind = $3, site = $4, conditions = $5, used = $6 WHERE id = $7",
            *[v[c] for c in PROMO_COLS], item_id)
        if res == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Не найдено")
        return {"success": True}


@app.delete("/api/promocodes/{item_id}")
async def delete_promocode(item_id: int, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        if await db.execute("DELETE FROM promo_codes WHERE id = $1", item_id) == "DELETE 0":
            raise HTTPException(status_code=404, detail="Не найдено")
        return {"success": True}


class SitePromoIn(BaseModel):
    code: str
    value: int = 0
    value_kind: str = "rub"  # 'rub' or 'percent'
    max_uses: int = 0        # 0: as many times as people order
    min_order: int = 0
    active: bool = True
    note: str = ""
    all_products: bool = False  # also on products marked "промокоды не действуют"


SITE_PROMO_COLS = ("code", "value", "value_kind", "max_uses", "min_order", "active", "note", "all_products")


def clean_site_promo(p: SitePromoIn) -> dict:
    code = normalize_promo(p.code)
    if len(code) < 3:
        raise ValueError("Промокод: от 3 знаков, латинские буквы и цифры")
    if p.value_kind not in ("percent", "rub"):
        raise ValueError("Неверный тип скидки")
    if p.value <= 0 or (p.value_kind == "percent" and p.value > 90):
        raise ValueError("Скидка: больше нуля и не больше 90%")
    if p.max_uses < 0 or p.min_order < 0:
        raise ValueError("Число использований и сумма заказа не могут быть меньше нуля")
    return {"code": code, "value": p.value, "value_kind": p.value_kind, "max_uses": p.max_uses,
            "min_order": p.min_order, "active": bool(p.active), "note": p.note.strip()[:2000],
            "all_products": bool(p.all_products)}


@app.get("/api/site-promos")
async def list_site_promos(admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        rows = await db.fetch(
            "SELECT p.id, " + ", ".join("p." + c for c in SITE_PROMO_COLS) + ", "
            "(SELECT count(*) FROM site_promo_uses u WHERE u.code = p.code AND u.used) AS used_count, "
            "(SELECT count(*) FROM site_promo_uses u WHERE u.code = p.code) AS taken_count "
            "FROM site_promos p ORDER BY p.id DESC")
        return {"items": [dict(r) for r in rows]}


@app.post("/api/site-promos")
async def create_site_promo(p: SitePromoIn, admin: dict = Depends(require_admin)):
    v = _valid(clean_site_promo, p)
    async with pool.acquire() as db:
        new_id = await db.fetchval(
            "INSERT INTO site_promos (code, value, value_kind, max_uses, min_order, active, note, all_products) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8) ON CONFLICT (code) DO NOTHING RETURNING id",
            *[v[c] for c in SITE_PROMO_COLS])
        if not new_id:
            raise HTTPException(status_code=400, detail=f"Промокод {v['code']} уже есть")
        return {"success": True, "id": new_id}


@app.put("/api/site-promos/{item_id}")
async def update_site_promo(item_id: int, p: SitePromoIn, admin: dict = Depends(require_admin)):
    v = _valid(clean_site_promo, p)
    async with pool.acquire() as db:
        async with db.transaction():
            old = await db.fetchval("SELECT code FROM site_promos WHERE id = $1", item_id)
            if old is None:
                raise HTTPException(status_code=404, detail="Не найдено")
            if v["code"] != old and await db.fetchval("SELECT 1 FROM site_promos WHERE code = $1", v["code"]):
                raise HTTPException(status_code=400, detail=f"Промокод {v['code']} уже есть")
            await db.execute(
                "UPDATE site_promos SET code = $1, value = $2, value_kind = $3, max_uses = $4, min_order = $5, active = $6, note = $7, all_products = $8 WHERE id = $9",
                *[v[c] for c in SITE_PROMO_COLS], item_id)
            # a renamed code keeps its history of uses
            await db.execute("UPDATE site_promo_uses SET code = $1 WHERE code = $2", v["code"], old)
        return {"success": True}


@app.delete("/api/site-promos/{item_id}")
async def delete_site_promo(item_id: int, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        if await db.execute("DELETE FROM site_promos WHERE id = $1", item_id) == "DELETE 0":
            raise HTTPException(status_code=404, detail="Не найдено")
        return {"success": True}


# ======================= Accounting (see finance.py for the rules) =======================
FINAL_STATUS = "Выдано"
ORDER_FIN_COLS = ("id, items, status, total_price, paid_amount, cost_price, delivery_cost, planned_purchase_cost, "
                  "planned_shipping, product_kind, completed_at, archived, order_date, created_at, photo_id")


async def fin_get(db, key, default=None):
    raw = await db.fetchval("SELECT value FROM finance_settings WHERE key = $1", key)
    return json.loads(raw) if raw else default


async def fin_set(db, key, value):
    await db.execute("INSERT INTO finance_settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value = $2",
                     key, json.dumps(value, ensure_ascii=False))


async def fin_settings(db):
    return F.merged_settings(await fin_get(db, "settings", {}))


async def usd_rate(db, settings, force=False):
    """(rate with markup, CBR rate, day) — the CBR rate is fetched once a day and kept in the settings table."""
    cached = await fin_get(db, "fx", {}) or {}
    today = datetime.now(timezone(timedelta(hours=3))).date().isoformat()
    if force or cached.get("day") != today or not cached.get("cbr"):
        for url in ("https://www.cbr-xml-daily.ru/daily_json.js", "https://www.cbr.ru/scripts/XML_daily.asp"):
            try:
                async with httpx.AsyncClient(verify=SSL_VERIFY, timeout=10, headers={"User-Agent": "Mozilla/5.0"}) as client:
                    r = await client.get(url)
                cbr = F.parse_cbr_usd(r.content) if r.status_code == 200 else None
            except Exception as e:
                print(f"CBR rate from {url} failed: {e}")
                cbr = None
            if cbr:
                cached = {"cbr": cbr, "day": today}
                await fin_set(db, "fx", cached)
                break
    cbr = cached.get("cbr")
    return F.rate_with_markup(cbr, settings["fx_markup_pct"], settings.get("fx_add_rub", 0)), cbr, cached.get("day")


async def order_snapshot(db, qty_by_product, products):
    settings = await fin_settings(db)
    needs_rate = any((products.get(pid) or {}).get("purchase_usd") for pid in qty_by_product)
    rate = (await usd_rate(db, settings))[0] if needs_rate else None
    return F.planned_snapshot(qty_by_product, products, rate, settings)


async def recorded_flows(db, order_id):
    rows = await db.fetch("SELECT kind, SUM(amount)::int AS total FROM finance_events WHERE order_id = $1 GROUP BY kind", order_id)
    return {r["kind"]: r["total"] for r in rows}


async def reconcile_order(db, order_id, deleted=False, note=""):
    """Bring the order's money history in line with its current state (best effort: never breaks the order flow)."""
    try:
        o = await db.fetchrow(f"SELECT {ORDER_FIN_COLS} FROM orders WHERE id = $1", order_id)
        if not o:
            return
        settings = await fin_settings(db)
        events = F.reconcile(F.expected_flows(dict(o), settings, deleted), await recorded_flows(db, order_id), settings["tax_pct"])
        if events:
            await db.executemany("INSERT INTO finance_events (order_id, kind, amount, note) VALUES ($1, $2, $3, $4)",
                                 [(order_id, k, a, note) for k, a in events])
    except Exception as e:
        print(f"accounting reconcile of order {order_id} failed: {e}")


async def reconcile_all(db, note):
    settings = await fin_settings(db)
    orders = await db.fetch(f"SELECT {ORDER_FIN_COLS} FROM orders")
    sums = await db.fetch("SELECT order_id, kind, SUM(amount)::int AS total FROM finance_events WHERE order_id IS NOT NULL GROUP BY order_id, kind")
    recorded = {}
    for r in sums:
        recorded.setdefault(r["order_id"], {})[r["kind"]] = r["total"]
    rows = []
    for o in orders:
        for k, a in F.reconcile(F.expected_flows(dict(o), settings), recorded.get(o["id"], {}), settings["tax_pct"]):
            rows.append((o["id"], k, a, note))
    if rows:
        await db.executemany("INSERT INTO finance_events (order_id, kind, amount, note) VALUES ($1, $2, $3, $4)", rows)
    return len(rows)


async def finance_baseline():
    """Once: record the current state of every existing order, dated today. Those events are older than the start of
    the accounting, so they are never counted; they only make later changes show up as differences."""
    try:
        async with pool.acquire() as db:
            if await fin_get(db, "baseline_at"):
                return
            n = await reconcile_all(db, "начальный снимок")
            await fin_set(db, "baseline_at", datetime.now(timezone.utc).date().isoformat())
            print(f"accounting baseline recorded: {n} events")
    except Exception as e:
        print(f"accounting baseline failed: {e}")


class FinanceSettingsIn(BaseModel):
    start_date: str
    start_balance: int = 0
    fx_markup_pct: float = 0
    fx_add_rub: float = 3
    tax_pct: float = 9.5
    status_stages: dict = {}
    shipping_norms: dict = {}


class WithdrawalIn(BaseModel):
    wd_date: str
    amount: int
    comment: str = ""


class OrderCostsIn(BaseModel):
    planned_purchase_cost: Optional[int] = None
    planned_shipping: Optional[int] = None
    cost_price: Optional[int] = None
    delivery_cost: Optional[int] = None


@app.get("/api/finance")
async def finance_overview(month: str = "", show_all_ops: bool = False, admin: dict = Depends(require_admin)):
    if not re.match(r"^\d{4}-\d{2}$", month or ""):
        month = datetime.now().strftime("%Y-%m")
    async with pool.acquire() as db:
        settings = await fin_settings(db)
        start = settings["start_date"]
        orders = [dict(o) for o in await db.fetch(f"SELECT {ORDER_FIN_COLS} FROM orders")]
        events = [dict(e) for e in await db.fetch(
            "SELECT e.id, e.created_at, e.order_id, e.kind, e.amount, e.note, COALESCE(o.items, '') AS items "
            "FROM finance_events e LEFT JOIN orders o ON o.id = e.order_id ORDER BY e.id DESC")]
        ledger = [dict(l) for l in await db.fetch("SELECT id, entry_date, description, amount, entry_type FROM ledger_entries")]
        withdrawals = [dict(w) for w in await db.fetch("SELECT id, wd_date, amount, comment FROM owner_withdrawals ORDER BY wd_date DESC, id DESC")]
        rate, cbr, day = await usd_rate(db, settings)
        no_price = await db.fetchval("SELECT count(*) FROM products WHERE (purchase_usd IS NULL OR purchase_usd <= 0)")
        baseline_at = await fin_get(db, "baseline_at")
    out = F.summary(orders, events, ledger, withdrawals, settings, month)
    if no_price:
        out["attention"].append({"count": no_price, "text": "товаров каталога без закупочной цены в $ (новые заказы на них будут без плана)"})
    start_day = F.parse_day(start)
    ops = [e for e in events if show_all_ops or (F.parse_day(e["created_at"]) or start_day) >= start_day]
    out.update({
        "settings": settings, "fx": {"rate": rate, "cbr": cbr, "day": day}, "baseline_at": baseline_at,
        "withdrawals": withdrawals,
        "operations": [{**e, "created_at": e["created_at"].isoformat()} for e in ops[:500]],
    })
    return out


@app.put("/api/finance/settings")
async def finance_save_settings(body: FinanceSettingsIn, admin: dict = Depends(require_admin)):
    start = F.parse_day(body.start_date)
    if not start:
        raise HTTPException(status_code=400, detail="Неверная дата начала учёта")
    if not (0 <= body.tax_pct < 50) or not (-50 < body.fx_markup_pct < 100) or not (-50 < body.fx_add_rub < 100):
        raise HTTPException(status_code=400, detail="Неверный процент")
    stages = {str(k): int(v) for k, v in body.status_stages.items() if int(v) in range(0, 5)}
    norms = {str(k).strip(): int(v) for k, v in body.shipping_norms.items() if str(k).strip() and str(v).strip() and int(v) > 0}
    async with pool.acquire() as db:
        old = await fin_get(db, "settings", {})
        await fin_set(db, "settings", {"start_date": start.isoformat(), "start_balance": body.start_balance,
                                       "fx_markup_pct": body.fx_markup_pct, "fx_add_rub": body.fx_add_rub, "tax_pct": body.tax_pct,
                                       "status_stages": stages, "shipping_norms": norms})
        corrected = 0
        if (old or {}).get("status_stages", {}) != stages or (old or {}).get("shipping_norms", {}) != norms:
            corrected = await reconcile_all(db, "пересчёт после изменения настроек")
    return {"success": True, "corrected": corrected}


@app.post("/api/finance/fx/refresh")
async def finance_refresh_fx(admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        rate, cbr, day = await usd_rate(db, await fin_settings(db), force=True)
    if not cbr:
        raise HTTPException(status_code=502, detail="Не удалось получить курс ЦБ")
    return {"rate": rate, "cbr": cbr, "day": day}


@app.post("/api/finance/withdrawals")
async def finance_add_withdrawal(body: WithdrawalIn, admin: dict = Depends(require_admin)):
    day = F.parse_day(body.wd_date)
    if not day or body.amount <= 0:
        raise HTTPException(status_code=400, detail="Укажите дату и сумму")
    async with pool.acquire() as db:
        new_id = await db.fetchval("INSERT INTO owner_withdrawals (wd_date, amount, comment) VALUES ($1, $2, $3) RETURNING id",
                                   day.isoformat(), body.amount, body.comment.strip()[:500])
    return {"success": True, "id": new_id}


@app.delete("/api/finance/withdrawals/{wd_id}")
async def finance_delete_withdrawal(wd_id: int, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        if await db.execute("DELETE FROM owner_withdrawals WHERE id = $1", wd_id) == "DELETE 0":
            raise HTTPException(status_code=404, detail="Не найдено")
    return {"success": True}


@app.patch("/api/orders/{order_id}/costs")
async def update_order_costs(order_id: int, body: OrderCostsIn, admin: dict = Depends(require_admin)):
    """Planned and actual costs of one order, edited from the accounting table. Only the sent fields change."""
    vals = {k: (max(0, int(v)) if v is not None else None) for k, v in body.model_dump(exclude_unset=True).items()}
    for k in ("cost_price", "delivery_cost"):
        if k in vals and vals[k] is None:
            vals[k] = 0
    if not vals:
        return {"success": True}
    sets = ", ".join(f"{k} = ${i}" for i, k in enumerate(vals, start=1))
    async with pool.acquire() as db:
        res = await db.execute(f"UPDATE orders SET {sets} WHERE id = ${len(vals) + 1}", *vals.values(), order_id)
        if res == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Order not found")
        await reconcile_order(db, order_id, note="изменение себестоимости/доставки")
    return {"success": True}


class DescribeIn(BaseModel):
    name: str
    figure_number: str = ""
    category: str = ""
    series: str = ""
    badge: str = ""


# Style taken from descriptions the shop wrote itself: search-friendly, gift angle, names in both languages.
# Their false bits (an "exclusive" series, "bobblehead") are left out of the examples on purpose.
DESCRIBE_SYSTEM_PROMPT = (
    "Ты пишешь описания товаров для интернет-магазина коллекционных фигурок, чтобы их находили в поиске. Пиши по-русски, 3–4 предложения.\n"
    "Естественно вплетай ключевые слова: название бренда и линейки (например Funko Pop), «коллекционная виниловая фигурка», "
    "имя персонажа по-английски и в скобках по-русски, название фильма, сериала или игры по-английски и в скобках его официальное русское название, номер фигурки, "
    "(уточнение варианта в скобках, например Glow, Doomsday, Scarecrow Mask, оставляй по-английски и не переводи; названия студий и каналов вроде Cartoon Network, Marvel, DC не переводи; если не знаешь, как имя пишется по-русски, оставь только английское), "
    "«оригинальная», «фирменная коробка», «подарок для фанатов». Одно предложение о персонаже: кто он и чем известен.\n"
    "Строго: не выдумывай эксклюзивность, тираж, даты выхода, размер, комплектацию, позу и аксессуары фигурки; "
    "эксклюзив или стикер называй только если он есть во входных данных. Бренд называй только если он дан или очевиден из линейки.\n"
    "Не используй тире (— и –), строй предложения через запятые и точки. Без эмодзи, без кавычек вокруг текста, без восклицаний.\n\n"
    "Пример 1. Вход: Название: Paul Atreides; Номер: 2152; Бренд: Funko; Серия: Dune.\n"
    "Ответ: Оригинальная коллекционная виниловая фигурка Funko Pop Paul Atreides (Пол Атрейдес) из вселенной Dune (Дюна). "
    "Пол, наследник дома Атрейдес, которому предстоит стать лидером фрименов на Арракисе. Фигурка под номером 2152 поставляется "
    "в фирменной коробке и станет отличным подарком для фанатов фильма и книг Фрэнка Герберта.\n\n"
    "Пример 2. Вход: Название: Saul Goodman; Номер: 1938; Бренд: Funko; Серия: Better Call Saul.\n"
    "Ответ: Коллекционная виниловая фигурка Funko Pop Saul Goodman (Сол Гудман) из сериалов Better Call Saul (Лучше звоните Солу) "
    "и Breaking Bad (Во все тяжкие). Сол, изворотливый адвокат из Альбукерке, которого невозможно забыть благодаря кричащим костюмам "
    "и умению выкрутиться из любой ситуации. Оригинальная фигурка под номером 1938 в фирменной коробке станет украшением полки "
    "и отличным подарком для фанатов сериала."
)


def describe_user_prompt(p):
    """The product facts the model may use, one per line; empty fields are left out."""
    rows = [("Название", p.name), ("Номер", p.figure_number), ("Бренд", p.category), ("Серия", p.series), ("Стикер", p.badge)]
    return "\n".join(f"{k}: {v.strip()[:200]}" for k, v in rows if (v or "").strip())


def clean_description(text):
    """Model output -> one tidy paragraph without wrapping quotes or markdown."""
    t = re.sub(r"[*_#`]+", "", (text or "").strip()).strip().strip('"«»').strip()
    t = re.sub(r"\s*[—–]\s*|\s+-\s+", ", ", t)  # the shop asked for no dashes; a comma reads naturally in their place
    t = re.sub(r",\s*,", ",", t)
    return re.sub(r"\s*\n\s*", " ", t)[:2000]


async def gigachat_token(client):
    """An access token lives 30 minutes; a new one is asked for a minute before the old one ends."""
    if GIGACHAT_TOKEN["value"] and time.time() < GIGACHAT_TOKEN["expires"] - 60:
        return GIGACHAT_TOKEN["value"]
    r = await client.post("https://ngw.devices.sberbank.ru:9443/api/v2/oauth", data={"scope": GIGACHAT_SCOPE},
                          headers={"Authorization": f"Basic {GIGACHAT_AUTH_KEY}", "RqUID": str(uuid.uuid4()), "Accept": "application/json"})
    data = r.json()
    if r.status_code != 200 or "access_token" not in data:
        raise RuntimeError(f"GigaChat auth {r.status_code}: {str(data)[:200]}")
    GIGACHAT_TOKEN.update(value=data["access_token"], expires=data["expires_at"] / 1000)
    return GIGACHAT_TOKEN["value"]


async def describe_with_gigachat(body):
    async with httpx.AsyncClient(verify=SSL_VERIFY, timeout=httpx.Timeout(60.0, connect=10.0)) as client:
        try:
            token = await gigachat_token(client)
        except Exception as exc:
            print(f"GigaChat token failed: {exc!r}")
            return ""
        for model in GIGACHAT_MODELS:
            try:
                r = await client.post(
                    "https://gigachat.devices.sberbank.ru/api/v1/chat/completions",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"model": model, "temperature": 0.2, "max_tokens": 900,
                          "messages": [{"role": "system", "content": DESCRIBE_SYSTEM_PROMPT},
                                       {"role": "user", "content": describe_user_prompt(body)}]})
                data = r.json()
                if r.status_code == 200:
                    text = clean_description(data["choices"][0]["message"]["content"])
                    if text:
                        return text
                else:
                    print(f"GigaChat {model} error {r.status_code}: {str(data)[:300]}")
            except Exception as exc:
                print(f"GigaChat {model} request failed: {exc!r}")
    return ""


@app.post("/api/ai/describe")
async def ai_describe(body: DescribeIn, admin: dict = Depends(require_admin)):
    if not GIGACHAT_AUTH_KEY and not GROQ_API_KEY:
        raise HTTPException(status_code=503, detail="Генерация описаний выключена: на сервере не задан GIGACHAT_AUTH_KEY или GROQ_API_KEY")
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="Сначала укажите название товара")
    text = await describe_with_gigachat(body) if GIGACHAT_AUTH_KEY else ""
    if text:
        return {"description": text}
    if not GROQ_API_KEY:
        raise HTTPException(status_code=502, detail="Сервис генерации не ответил, попробуйте ещё раз через минуту")
    async with httpx.AsyncClient(verify=SSL_VERIFY, timeout=httpx.Timeout(45.0, connect=10.0), headers=RELAY_HEADERS) as client:
        for model in GROQ_MODELS:
            try:
                r = await client.post(
                    f"{GROQ_API}/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                    json={"model": model, "temperature": 0.2, "max_tokens": 900 if model.startswith("qwen") else 2500, "reasoning_effort": "medium" if not model.startswith("qwen") else "none",
                          "messages": [{"role": "system", "content": DESCRIBE_SYSTEM_PROMPT},
                                       {"role": "user", "content": describe_user_prompt(body)}]})
                data = r.json()
                if r.status_code == 200:
                    text = clean_description(data["choices"][0]["message"]["content"])
                    if text:
                        break
                else:
                    print(f"Groq {model} error {r.status_code}: {str(data)[:300]}")
            except Exception as exc:
                print(f"Groq {model} request failed: {exc!r}")
    if not text:
        raise HTTPException(status_code=502, detail="Сервис генерации не ответил, попробуйте ещё раз через минуту")
    return {"description": text}


# ======================= The shop's promo codes =======================
# Admins create them: rubles or a percent off the goods, optionally limited in uses and by the order sum.
# Game prizes are no longer taken at checkout.
def normalize_promo(code):
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())[:32]


def promo_discount(value, value_kind, total):
    return round(total * value / 100) if value_kind == "percent" else value


async def lookup_site_promo(db, code, total):
    """(rubles off, message): rubles off is None with a reason when the code cannot be used for this sum."""
    row = await db.fetchrow("SELECT value, value_kind, max_uses, min_order, active FROM site_promos WHERE code = $1", normalize_promo(code))
    if not row or not row["active"]:
        return None, "Промокод не найден"
    if row["max_uses"] and await db.fetchval("SELECT count(*) FROM site_promo_uses WHERE code = $1", normalize_promo(code)) >= row["max_uses"]:
        return None, "Промокод закончился"
    if total < row["min_order"]:
        return None, f"Промокод действует для заказа от {row['min_order']:,} ₽".replace(",", " ")
    amount = promo_discount(row["value"], row["value_kind"], total)
    if amount >= total:
        return None, f"Промокод на {amount:,} ₽ действует для заказа дороже {amount:,} ₽".replace(",", " ")
    return amount, ""


async def release_promo(db, order_id):
    """An order that will never be paid gives its promo code back."""
    await db.execute("DELETE FROM promo_redemptions WHERE order_id = $1 AND NOT used", order_id)
    await db.execute("DELETE FROM site_promo_uses WHERE order_id = $1 AND NOT used", order_id)


class PromoCheckIn(BaseModel):
    code: str
    total: int = 0       # goods the promo codes may discount
    total_all: int = 0   # every product in the cart (for codes that work on all products)


@app.post("/api/promo/check")
async def promo_check(request: Request, body: PromoCheckIn):
    now = time.time()
    keys = {f"promo:{client_ip(request)}": 15}
    async with pool.acquire() as db:
        if await throttle_is_blocked(db, list(keys), now):
            raise HTTPException(status_code=429, detail="Слишком много попыток, попробуйте через 15 минут")
        all_products = bool(await db.fetchval("SELECT all_products FROM site_promos WHERE code = $1", normalize_promo(body.code)))
        goods = max(body.total, body.total_all) if all_products else body.total
        if goods <= 0:
            raise HTTPException(status_code=400, detail="Промокоды не действуют на товары в корзине")
        amount, message = await lookup_site_promo(db, body.code, max(0, goods))
        if amount is None:
            if message == "Промокод не найден":
                await throttle_register_failure(db, keys, now)
            raise HTTPException(status_code=400, detail=message)
        row = await db.fetchrow("SELECT value, value_kind FROM site_promos WHERE code = $1", normalize_promo(body.code))
    return {"code": normalize_promo(body.code), "amount": amount, "value": row["value"], "value_kind": row["value_kind"],
            "all_products": all_products}


@app.get("/api/ledger")
async def get_ledger(admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        entries = await db.fetch("SELECT id, entry_date, description, amount, entry_type FROM ledger_entries ORDER BY id DESC")
        return {"entries": [dict(e) for e in entries]}

@app.post("/api/ledger")
async def create_ledger_entry(entry: LedgerEntryCreate, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        new_id = await db.fetchval(
            "INSERT INTO ledger_entries (entry_date, description, amount, entry_type) VALUES ($1, $2, $3, $4) RETURNING id",
            entry.entry_date, entry.description, entry.amount, entry.entry_type
        )
        return {"success": True, "id": new_id}

@app.put("/api/ledger/{entry_id}")
async def update_ledger_entry(entry_id: int, entry: LedgerEntryCreate, admin: dict = Depends(require_admin)):
    if entry.entry_type not in ("income", "expense") or entry.amount <= 0:
        raise HTTPException(status_code=400, detail="Неверная сумма или тип")
    async with pool.acquire() as db:
        res = await db.execute(
            "UPDATE ledger_entries SET entry_date = $1, description = $2, amount = $3, entry_type = $4 WHERE id = $5",
            entry.entry_date, entry.description, entry.amount, entry.entry_type, entry_id
        )
        if res == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Entry not found")
        return {"success": True}

@app.delete("/api/ledger/{entry_id}")
async def delete_ledger_entry(entry_id: int, admin: dict = Depends(require_admin)):
    async with pool.acquire() as db:
        res = await db.execute("DELETE FROM ledger_entries WHERE id = $1", entry_id)
        if res == "DELETE 0":
            raise HTTPException(status_code=404, detail="Entry not found")
        return {"success": True}

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")


def valid_email(value):
    return bool(EMAIL_RE.match((value or "").strip()))


# country codes of clients from nearby countries who may type their number without the "+"
FOREIGN_PHONE_CODES = ("375", "380", "374", "994", "995", "996", "998", "992", "993", "373", "370", "371", "372")


def normalize_phone(value):
    """+7XXXXXXXXXX for Russia and Kazakhstan (accepts +7, 8 or no prefix), +<code><number> for other countries
    (Belarus and others, written with "+" or with the country code), or None. Any separators are fine.
    It checks the shape only: whether the number really exists can be confirmed only by an SMS."""
    raw = (value or "").strip()
    digits = re.sub(r"\D", "", raw)
    if len(set(digits)) <= 1:
        return None
    if len(digits) == 11 and digits[0] in "78":
        local = digits[1:]
    else:
        local = digits
    if len(local) == 10 and local[0] in "3456789" and len(set(local)) > 1:
        return "+7" + local
    if (raw.startswith("+") or digits.startswith(FOREIGN_PHONE_CODES)) and 11 <= len(digits) <= 15 and digits[0] not in "078":
        return "+" + digits
    return None


# Extra domains that should 301 to the main one. Opt-in via env so a typo can never lock the site out.
CANONICAL_HOST = os.getenv("CANONICAL_HOST", "funkostop.org").strip().lower()
def build_redirect_hosts(canonical, extra_csv):
    hosts = {h.strip().lower() for h in (extra_csv or "").split(",") if h.strip()}
    hosts.add("www." + canonical)
    return hosts


REDIRECT_HOSTS = build_redirect_hosts(CANONICAL_HOST, os.getenv("REDIRECT_HOSTS", ""))


@app.middleware("http")
async def redirect_to_canonical_host(request: Request, call_next):
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if host in REDIRECT_HOSTS and host != CANONICAL_HOST:
        target = f"https://{CANONICAL_HOST}{request.url.path}"
        if request.url.query:
            target += f"?{request.url.query}"
        return RedirectResponse(target, status_code=301)
    return await call_next(request)


def make_link_key():
    return secrets.token_urlsafe(9)


def product_visible(row, is_admin, key):
    """A hidden product is reachable only by admins or with its own random link key."""
    if not row.get("hidden"):
        return True
    if is_admin:
        return True
    stored = row.get("link_key") or ""
    return bool(stored) and bool(key) and hmac.compare_digest(str(stored), str(key))


# Purchase prices and shipping plans of a product are the shop's private numbers: only admins ever receive them
PRODUCT_PRIVATE_FIELDS = ("link_key", "purchase_usd", "planned_shipping_rub", "purchase_source", "product_kind")


def product_payload(row, is_admin):
    item = dict(row)
    if not is_admin:
        for f in PRODUCT_PRIVATE_FIELDS:
            item.pop(f, None)
    return item


def public_catalog(rows, is_admin):
    """What the catalog list may show: hidden products and link keys are for admins only."""
    return [product_payload(r, is_admin) for r in rows if is_admin or not r.get("hidden")]


def request_is_admin(request):
    """Signature check only (cheap): the catalog list must not hit the users table on every page view."""
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return False
    try:
        payload = jwt.decode(auth.split(" ", 1)[1], SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        return False
    return payload.get("role") == "admin"


MAX_LINE_QTY = 99


def line_qty(item):
    """qty as the server trusts it: at least 1, at most MAX_LINE_QTY."""
    return min(MAX_LINE_QTY, max(1, item.qty))


def aggregate_cart_qty(items):
    """{product_id: total qty}; a line with qty < 1 counts as 1, the same rule the price calculation uses."""
    totals = {}
    for it in items:
        totals[it.id] = totals.get(it.id, 0) + line_qty(it)
    return totals


def checkout_lines(items, products_by_id):
    """One line per figure of the cart (two of the same are two lines, cart order kept): becomes one order each."""
    qty = aggregate_cart_qty(items)
    lines = []
    for pid in dict.fromkeys(it.id for it in items):
        product = products_by_id[pid]
        unit = product["final_price"] if (product["final_price"] or 0) > 0 else product["price"]
        line = {"pid": pid, "qty": 1, "text": order_line_text(product, 1),
                "total": unit, "photo": first_photo_id(product.get("photo_id"))}
        lines.extend(dict(line) for _ in range(qty[pid]))
    return lines


def split_discount(totals, discount):
    """Rubles off for each order of a purchase, in proportion to its sum; the parts add up to the whole discount."""
    whole = sum(totals)
    if not discount or not whole:
        return [0] * len(totals)
    exact = [discount * t / whole for t in totals]
    parts = [int(x) for x in exact]
    for i in sorted(range(len(totals)), key=lambda i: exact[i] - parts[i], reverse=True)[:discount - sum(parts)]:
        parts[i] += 1
    return parts


def orders_label(ids):
    return ", ".join(f"#{i}" for i in ids)


def combine_orders(rows):
    """The orders of one purchase as one for the admin alert and the client's e-mail."""
    first = dict(rows[0])
    return {**first, "id": orders_label([r["id"] for r in rows]).lstrip("#"),
            "items": "\n".join(r["items"] for r in rows),
            "total_price": sum(int(r["total_price"] or 0) for r in rows),
            "paid_amount": sum(int(r["paid_amount"] or 0) for r in rows)}


def order_line_text(product, qty):
    """One order line in the house format of older orders: '<number> - <name>' plus ' xN' for several pieces."""
    number = (product.get("figure_number") or "").strip()
    text = f"{number} - {product['name']}" if number else product["name"]
    return f"{text} x{qty}" if qty > 1 else text


AWAITING_PAYMENT = "Ожидает оплаты"


def _h(text):
    import html as _html
    return _html.escape(str(text if text is not None else ""))


def login_box_html(login, ink="#141414", muted="#6B6B6B"):
    """The cabinet login (client id and password) as an e-mail block; empty without a login."""
    if not login:
        return ""
    cid, pwd = login
    cell = f'padding:4px 0;font:15px Arial,sans-serif;color:{ink};'
    return f"""<tr><td style="padding:18px 28px 4px;">
    <div style="border:2px solid {ink};border-radius:12px;padding:14px 16px;">
      <div style="font:bold 12px Arial,sans-serif;letter-spacing:1px;text-transform:uppercase;color:{muted};margin-bottom:8px;">Вход в личный кабинет</div>
      <table role="presentation" cellpadding="0" cellspacing="0">
        <tr><td style="{cell}color:{muted};width:90px;">ID</td><td style="{cell}font-weight:bold;">{_h(str(cid))}</td></tr>
        <tr><td style="{cell}color:{muted};">Пароль</td><td style="{cell}font-weight:bold;font-family:monospace;">{_h(str(pwd or ""))}</td></tr>
      </table>
      <div style="margin-top:8px;font:13px/1.4 Arial,sans-serif;color:{muted};">Войдите на <a href="{SITE_URL}/orders" style="color:{ink};">funkostop.org</a> → «Войти»: там статусы заказов и доплата.</div>
    </div></td></tr>"""


def order_email(order, note="", login=None):
    """(subject, html, plain text) of the 'order placed' e-mail. Order facts first, then the cabinet login, the client's details at the end."""
    oid = order["id"]
    total = int(order["total_price"] or 0)
    paid = int(order["paid_amount"] or 0)
    left = max(0, total - paid)
    lines = [l.strip() for l in str(order["items"] or "").split("\n") if l.strip()]
    photo = first_photo_id(order.get("photo_id") if hasattr(order, "get") else order["photo_id"])
    delivery = ""
    for part in str(note or "").split("\n"):
        if part.startswith("📦 Доставка:"):
            delivery = part.split(":", 1)[1].strip()
    red, ink, muted, line = "#B3121B", "#141414", "#6B6B6B", "#E8E4DE"
    rows = "".join(
        f'<tr><td style="padding:8px 0;border-bottom:1px solid {line};font:15px/1.4 Arial,sans-serif;color:{ink};">{_h(l)}</td></tr>'
        for l in lines)
    # an order keeps one photo for all its items, so a picture next to the list was misleading: no picture
    img = ""
    money = [("Сумма заказа", f"{total:,} ₽".replace(",", " "), ink), ("Оплачено", f"{paid:,} ₽".replace(",", " "), "#1E8E3E")]
    if left:
        money.append(("Осталось доплатить", f"{left:,} ₽".replace(",", " "), red))
    money_rows = "".join(
        f'<tr><td style="padding:4px 0;font:14px Arial,sans-serif;color:{muted};">{k}</td>'
        f'<td align="right" style="padding:4px 0;font:bold 15px Arial,sans-serif;color:{c};">{v}</td></tr>' for k, v, c in money)
    details = [("Получатель", order["customer_name"]), ("Телефон", order["customer_phone"])]
    if delivery:
        details.append(("Доставка", delivery))
    details_rows = "".join(
        f'<tr><td style="padding:3px 0;font:13px Arial,sans-serif;color:{muted};width:110px;">{k}</td>'
        f'<td style="padding:3px 0;font:13px Arial,sans-serif;color:{ink};">{_h(v) or "—"}</td></tr>' for k, v in details)
    html = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Заказ #{oid}</title></head>
<body style="margin:0;padding:0;background:#EFEBE5;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#EFEBE5;"><tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#FFFFFF;border-radius:16px;overflow:hidden;">
  <tr><td style="background:{red};padding:28px 28px 26px;">
    <div style="font:normal 24px/1 Impact,'Arial Narrow',Arial,sans-serif;letter-spacing:1px;color:#FFFFFF;">FUNKO STOP</div>
    <div style="margin-top:22px;font:normal 32px/1.05 Impact,'Arial Narrow',Arial,sans-serif;text-transform:uppercase;color:#FFFFFF;">Заказ #{oid} оформлен</div>
    <div style="margin-top:10px;font:15px/1.5 Arial,sans-serif;color:#FFE3E3;">Спасибо! Оплата получена, заказ ушёл в работу. Статус — в личном кабинете и в боте @funkostop_bot.</div>
  </td></tr>
  <tr><td style="padding:24px 28px 8px;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>{img}
      <td valign="top"><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table></td>
    </tr></table>
  </td></tr>
  <tr><td style="padding:8px 28px 4px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-top:2px solid {ink};padding-top:8px;">{money_rows}</table></td></tr>
  <tr><td align="center" style="padding:22px 28px 6px;">
    <a href="{SITE_URL}/orders" style="display:inline-block;padding:14px 30px;background:{ink};color:#FFFFFF;border-radius:999px;font:bold 15px Arial,sans-serif;text-decoration:none;">Открыть личный кабинет</a>
  </td></tr>
  {login_box_html(login, ink, muted)}
  <tr><td style="padding:22px 28px 6px;"><div style="font:bold 12px Arial,sans-serif;letter-spacing:1px;text-transform:uppercase;color:{muted};margin-bottom:6px;">Ваши данные</div>
    <table role="presentation" cellpadding="0" cellspacing="0">{details_rows}</table></td></tr>
  <tr><td style="padding:20px 28px 26px;font:12px/1.5 Arial,sans-serif;color:{muted};border-top:1px solid {line};">
    Вопросы по заказу — менеджеру в Telegram <a href="https://t.me/Funko_Stop" style="color:{red};">@Funko_Stop</a>.<br>
    Письмо отправлено, потому что вы оформили заказ на <a href="{SITE_URL}" style="color:{muted};">funkostop.org</a>.
  </td></tr>
</table></td></tr></table></body></html>"""
    text = "\n".join([
        f"Заказ #{oid} оформлен. Спасибо! Оплата получена, заказ ушёл в работу.", "",
        *lines, "",
        f"Сумма заказа: {total} ₽", f"Оплачено: {paid} ₽", *([f"Осталось доплатить: {left} ₽"] if left else []), "",
        f"Личный кабинет: {SITE_URL}/orders",
        *([f"Вход: ID {login[0]}, пароль {login[1]}"] if login else []),
        "Вопросы: Telegram @Funko_Stop",
    ])
    return f"Заказ #{oid} оформлен — Funko Stop", html, text


def login_reminder_email(logins):
    """(subject, html, plain text) of 'your cabinet login' for every client with this e-mail."""
    red, ink, muted = "#B3121B", "#141414", "#6B6B6B"
    boxes = "".join(login_box_html(x, ink, muted) for x in logins)
    html = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Вход в личный кабинет</title></head>
<body style="margin:0;padding:0;background:#EFEBE5;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#EFEBE5;"><tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#FFFFFF;border-radius:16px;overflow:hidden;">
  <tr><td style="background:{red};padding:28px 28px 26px;">
    <div style="font:normal 24px/1 Impact,'Arial Narrow',Arial,sans-serif;letter-spacing:1px;color:#FFFFFF;">FUNKO STOP</div>
    <div style="margin-top:22px;font:normal 30px/1.05 Impact,'Arial Narrow',Arial,sans-serif;text-transform:uppercase;color:#FFFFFF;">Данные для входа</div>
    <div style="margin-top:10px;font:15px/1.5 Arial,sans-serif;color:#FFE3E3;">Вы запросили ID и пароль от личного кабинета на funkostop.org.</div>
  </td></tr>
  {boxes}
  <tr><td style="padding:20px 28px 26px;font:12px/1.5 Arial,sans-serif;color:{muted};">
    Если вы не запрашивали это письмо, просто удалите его. Вопросы — менеджеру в Telegram <a href="https://t.me/Funko_Stop" style="color:{red};">@Funko_Stop</a>.
  </td></tr>
</table></td></tr></table></body></html>"""
    text = "\n".join(["Данные для входа в личный кабинет на funkostop.org:", "",
                      *[f"ID {cid}, пароль {pwd}" for cid, pwd in logins], "",
                      f"Вход: {SITE_URL}/orders", "Вопросы: Telegram @Funko_Stop"])
    return "Вход в личный кабинет — Funko Stop", html, text


def _smtp_send(to_addr, subject, html, text):
    import smtplib
    from email.message import EmailMessage
    from email.utils import formataddr, make_msgid
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((MAIL_FROM_NAME, MAIL_FROM))
    if MAIL_REPLY_TO:
        msg["Reply-To"] = MAIL_REPLY_TO
    msg["To"] = to_addr
    msg["Message-ID"] = make_msgid(domain=MAIL_FROM.split("@")[-1] or None)
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    if SMTP_PORT == 465:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.login(SMTP_USER, SMTP_PASSWORD)
            s.send_message(msg)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASSWORD)
            s.send_message(msg)


# What the client reads under the new status: one plain sentence per stage of the order
STATUS_MAIL_HINTS = {
    "Заказ принят в обработку": "Мы получили заказ и готовим выкуп.",
    "Заказ ожидает отправки из магазина": "Фигурка выкуплена, ждём, когда магазин её отправит.",
    "Заказ едет на склад США": "Посылка едет на наш склад в США.",
    "Заказ начал сортировку на складе США": "Посылка на складе в США, её готовят к отправке в Россию.",
    "Ожидает рассылки из США": "Ждём отправки со склада в США.",
    "Ожидает выхода в продажу": "Это предзаказ: ждём официального выхода фигурки.",
    "Заказ отправлен из США на наш склад в Россию": "Посылка летит в Россию.",
    "Заказ проходит таможенное оформление": "Посылка проходит таможню.",
    "Заказ прибыл в магазин и готов к выдаче": "Заказ в Москве и готов к выдаче или отправке. Напишите менеджеру, как удобнее получить.",
    "Выдано": "Заказ выдан. Спасибо, что выбрали Funko Stop!",
}


def status_email(order, status):
    """(subject, html, text) of the 'your order changed status' e-mail."""
    oid = order["id"]
    total = int(order["total_price"] or 0)
    paid = int(order["paid_amount"] or 0)
    left = max(0, total - paid)
    hint = STATUS_MAIL_HINTS.get(status, "")
    red, ink, muted, line = "#B3121B", "#141414", "#6B6B6B", "#E8E4DE"
    items = "".join(
        f'<tr><td style="padding:6px 0;border-bottom:1px solid {line};font:15px/1.4 Arial,sans-serif;color:{ink};">{_h(l.strip())}</td></tr>'
        for l in str(order["items"] or "").split("\n") if l.strip())
    rub = lambda v: f"{v:,} ₽".replace(",", " ")
    left_row = (f'<tr><td style="padding:4px 0;font:14px Arial,sans-serif;color:{muted};">Осталось доплатить</td>'
                f'<td align="right" style="padding:4px 0;font:bold 15px Arial,sans-serif;color:{red};">{rub(left)}</td></tr>') if left else ""
    html = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Заказ #{oid}</title></head>
<body style="margin:0;padding:0;background:#EFEBE5;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#EFEBE5;"><tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#FFFFFF;border-radius:16px;overflow:hidden;">
  <tr><td style="background:{ink};padding:24px 28px;">
    <div style="font:normal 22px/1 Impact,'Arial Narrow',Arial,sans-serif;letter-spacing:1px;color:#FFFFFF;">FUNKO <span style="color:#E5484D;">STOP</span></div>
    <div style="margin-top:18px;font:14px Arial,sans-serif;color:#BDBDBD;">Заказ #{oid}: новый статус</div>
    <div style="margin-top:6px;font:normal 26px/1.1 Impact,'Arial Narrow',Arial,sans-serif;text-transform:uppercase;color:#FFFFFF;">{_h(status)}</div>
    {f'<div style="margin-top:10px;font:15px/1.5 Arial,sans-serif;color:#E8E8E8;">{_h(hint)}</div>' if hint else ''}
  </td></tr>
  <tr><td style="padding:20px 28px 4px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{items}</table></td></tr>
  <tr><td style="padding:6px 28px 4px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0">
    <tr><td style="padding:4px 0;font:14px Arial,sans-serif;color:{muted};">Оплачено</td><td align="right" style="padding:4px 0;font:bold 15px Arial,sans-serif;color:{ink};">{rub(paid)} из {rub(total)}</td></tr>{left_row}
  </table></td></tr>
  <tr><td align="center" style="padding:20px 28px 8px;">
    <a href="{SITE_URL}/orders" style="display:inline-block;padding:13px 28px;background:{red};color:#FFFFFF;border-radius:999px;font:bold 15px Arial,sans-serif;text-decoration:none;">Открыть личный кабинет</a>
  </td></tr>
  <tr><td style="padding:18px 28px 24px;font:12px/1.5 Arial,sans-serif;color:{muted};border-top:1px solid {line};">
    Вопросы по заказу — менеджеру в Telegram <a href="https://t.me/Funko_Stop" style="color:{red};">@Funko_Stop</a>.<br>
    Письмо отправлено, потому что у вас есть заказ на <a href="{SITE_URL}" style="color:{muted};">funkostop.org</a>.
  </td></tr>
</table></td></tr></table></body></html>"""
    text = "\n".join([f"Заказ #{oid}: новый статус — {status}.", *([hint] if hint else []), "",
                      str(order["items"] or ""), "", f"Оплачено: {paid} из {total} ₽",
                      *([f"Осталось доплатить: {left} ₽"] if left else []), "", f"Личный кабинет: {SITE_URL}/orders"])
    short = status[len("Заказ "):] if status.startswith("Заказ ") else status
    return f"Заказ #{oid}: {short[:1].lower()}{short[1:]} — Funko Stop", html, text


MAIL_WARNED = {"at": 0.0}


async def warn_mail_failure(to_addr, error):
    """Tell the admins when client e-mails stop going out; at most once an hour, so a mail outage is not a flood."""
    if time.time() - MAIL_WARNED["at"] < 3600:
        return
    MAIL_WARNED["at"] = time.time()
    await notify_admins(f"⚠️ Письмо клиенту ({to_addr}) не ушло: {str(error)[:200] or type(error).__name__}. Проверьте настройки почты.")


# a short outage of the mail service (timeouts at night) must not lose a client's e-mail: two more tries, then a warning
MAIL_RETRY_DELAYS = (30, 120)


async def smtp_send_with_retries(to_addr, subject, html, text):
    """Sends the e-mail, trying again after 30 s and 2 min; raises the last error when every try failed."""
    for delay in (*MAIL_RETRY_DELAYS, None):
        try:
            await asyncio.to_thread(_smtp_send, to_addr, subject, html, text)
            return
        except Exception as e:
            if delay is None:
                raise
            print(f"e-mail to {to_addr} failed ({e!r}), next try in {delay} s")
            await asyncio.sleep(delay)


async def send_client_email(to_addr, subject, html, text):
    """Best effort: a failed e-mail is logged and never breaks the order flow."""
    if not (SMTP_USER and SMTP_PASSWORD):
        print("client e-mail skipped: SMTP_USER / SMTP_PASSWORD not set")
        return False
    if not to_addr or not valid_email(to_addr):
        return False
    try:
        await smtp_send_with_retries(to_addr, subject, html, text)
        return True
    except Exception as e:
        print(f"client e-mail failed: {e!r}")
        await warn_mail_failure(to_addr, e)
        return False


async def send_order_email(to_addr, order, note="", login=None):
    """Best effort: a failed e-mail is logged and never breaks the payment flow."""
    if not (SMTP_USER and SMTP_PASSWORD):
        print("order e-mail skipped: SMTP_USER / SMTP_PASSWORD not set")
        return False
    if not to_addr or not valid_email(to_addr):
        return False
    try:
        subject, html, text = order_email(order, note, login)
        await smtp_send_with_retries(to_addr, subject, html, text)
        return True
    except Exception as e:
        print(f"order e-mail to client failed: {e!r}")
        await warn_mail_failure(to_addr, e)
        return False


def paid_alert_text(order, client_id, email, note):
    """The admin message sent once the bank confirms the payment: everything the manager needs to start work."""
    lines = [
        paid_order_title(order["id"]),
        "",
        f"👤 Клиент #{client_id}: {order['customer_name']}",
        f"📞 Телефон: {order['customer_phone'] or '—'}",
        f"✈️ Telegram: {order['customer_tg'] or '—'}",
        f"✉️ Почта: {email or '—'}",
    ]
    if note:
        lines.append(note)
    lines += [
        "",
        f"🛒 **Позиции:**\n{order['items']}",
        "",
        f"💰 Сумма: {order['total_price']} ₽",
        f"💳 Оплачено: {order['paid_amount']} ₽ ({order['payment_type']})",
    ]
    return "\n".join(lines)


def new_order_title(order_id, payment_pending):
    if payment_pending:
        return f"🕓 **Заказ #{order_id} создан, но НЕ оплачен** (клиент ещё на странице оплаты)"
    return f"🔥 **Новый заказ #{order_id}**"


def paid_order_title(order_id):
    return f"✅ **ОПЛАЧЕН: заказ #{order_id}**"


def unit_price(product):
    """The price of one piece: the sale price when there is one."""
    return product["final_price"] if (product["final_price"] or 0) > 0 else product["price"]


def price_cart(items, products_by_id):
    """Total, order lines and first photo computed ONLY from database rows.
    Names, prices and photos sent by the browser are ignored: they are editable by any visitor."""
    total = 0
    lines = []
    first_photo = ""
    for it in items:
        product = products_by_id.get(it.id)
        if product is None:
            raise ValueError("Один из товаров в корзине больше недоступен. Обновите страницу.")
        unit = product["final_price"] if (product["final_price"] or 0) > 0 else product["price"]
        qty = line_qty(it)
        subtotal = unit * qty
        total += subtotal
        lines.append(order_line_text(product, qty))
        if not first_photo:
            first_photo = first_photo_id(product.get("photo_id"))
    return total, lines, first_photo


def dump_stock_items(pairs):
    return json.dumps([[int(pid), int(qty)] for pid, qty in pairs])


def parse_stock_items(value):
    """Read orders.stock_items back; anything malformed means 'nothing was reserved'."""
    try:
        data = json.loads(value or "")
        return [(int(pid), int(qty)) for pid, qty in data]
    except (ValueError, TypeError):
        return []


async def restore_stock(db, pairs):
    for pid, qty in pairs:
        await db.execute("UPDATE products SET stock_qty = stock_qty + $1 WHERE id = $2 AND stock_qty IS NOT NULL", qty, pid)


def first_photo_id(value):
    """Products may hold several photos as 'id1,id2'; orders and Telegram messages need just the first."""
    return (value or "").split(",")[0].strip()

def trim_transparent_margin(img, pad_ratio=0.03):
    """Crop fully transparent borders (cut-out photos arrive on a big empty square) and keep a little air."""
    if img.mode not in ("RGBA", "LA", "P"):
        return img
    rgba = img.convert("RGBA")
    box = rgba.getchannel("A").point(lambda a: 255 if a > 8 else 0).getbbox()
    if not box or box == (0, 0, rgba.width, rgba.height):
        return img
    pad = int(max(box[2] - box[0], box[3] - box[1]) * pad_ratio)
    box = (max(0, box[0] - pad), max(0, box[1] - pad), min(rgba.width, box[2] + pad), min(rgba.height, box[3] + pad))
    return rgba.crop(box)

def convert_to_webp(content):
    is_webp = len(content) > 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    img = Image.open(io.BytesIO(content))
    trimmed = trim_transparent_margin(img)
    if is_webp and trimmed is img:
        return content
    img = trimmed
    out_io = io.BytesIO()
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        if img.mode != "RGBA":
            img = img.convert("RGBA")
        img.save(out_io, format="WEBP", quality=92)
    else:
        img.save(out_io, format="WEBP", quality=85)
    return out_io.getvalue()

# --- Telegram Photo Proxy ---
def webp_to_mail_jpeg(webp_bytes, size=240):
    """Many mail clients (Outlook, Mail.ru, older Apple Mail) show no WebP: e-mails get a small JPEG on white."""
    img = Image.open(io.BytesIO(webp_bytes))
    img.thumbnail((size, size), Image.LANCZOS)
    canvas = Image.new("RGB", img.size, (255, 255, 255))
    canvas.paste(img.convert("RGBA"), mask=img.convert("RGBA").split()[-1])
    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=88)
    return out.getvalue()


HERO_W, HERO_H = 640, 800
HERO_VERSION = 5  # bump when the cut-out changes: browsers keep hero images for a year


def convex_hull(points):
    """Andrew's monotone chain; points are (x, y) tuples."""
    pts = sorted(set(points))
    if len(pts) < 3:
        return pts
    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def hero_cutout(content):
    return hero_cutout_info(content)[0]


def polygon_area(pts):
    return abs(sum(pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1] for i in range(len(pts)))) / 2


def hero_cutout_info(content):
    """(webp, is_box). A catalog packshot -> a 640x800 WebP for the home collage: the white studio backdrop removed, the box cropped to
    its outline and scaled to the same height, bottom-centred. Every box comes out the same size whatever the photo's
    margins. A photo whose edges are not a plain white backdrop is put on a rounded white card instead."""
    full = ImageOps.exif_transpose(Image.open(io.BytesIO(content))).convert("RGBA")
    img = full.copy()
    img.thumbnail((520, 520), Image.LANCZOS)  # the analysis only: small enough for a few tens of ms on a weak CPU
    w, h = img.size
    rgb = img.convert("RGB")
    r, g, b = rgb.split()
    lo = ImageChops.darker(ImageChops.darker(r, g), b)
    hi = ImageChops.lighter(ImageChops.lighter(r, g), b)
    # near-pure white with no colour cast; light-grey box panels stay
    white = ImageChops.multiply(lo.point(lambda v: 255 if v > 246 else 0), ImageChops.subtract(hi, lo).point(lambda v: 255 if v < 8 else 0))
    transparent = img.getchannel("A").point(lambda v: 255 if v < 30 else 0)
    white = ImageChops.lighter(white, transparent)

    edge = [(x, 0) for x in range(w)] + [(x, h - 1) for x in range(w)] + [(0, y) for y in range(h)] + [(w - 1, y) for y in range(h)]
    wp = white.load()
    if sum(1 for p in edge if wp[p] == 255) / len(edge) < 0.85:
        card = Image.new("RGBA", (HERO_W, HERO_H), (0, 0, 0, 0))
        mask = Image.new("L", (HERO_W, HERO_H), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 40, HERO_W - 1, HERO_H - 1), radius=36, fill=255)
        card.paste(Image.new("RGBA", (HERO_W, HERO_H), (255, 255, 255, 255)), (0, 0), mask)
        inner = img.copy()
        inner.thumbnail((HERO_W - 60, HERO_H - 100), Image.LANCZOS)
        card.alpha_composite(inner, ((HERO_W - inner.width) // 2, 40 + (HERO_H - 40 - inner.height) // 2))
        out = io.BytesIO()
        card.save(out, format="WEBP", quality=90)
        return out.getvalue(), False

    # no flood fill at all (a per-pixel Python loop froze the site on Render's small CPU): everything that is not
    # backdrop white belongs to the box, and the convex hull below fills the white lid and window inside it
    alpha = ImageChops.invert(white)
    # a box is convex: its white lid and window touch the backdrop and were flooded too. The convex hull of what is
    # left restores them with straight, clean edges (no staircase on the lid corners). Specks are dropped first.
    solid = alpha.filter(ImageFilter.MinFilter(5)).filter(ImageFilter.MaxFilter(5))
    pts = []
    for y in range(h):
        bb = solid.crop((0, y, w, y + 1)).getbbox()
        if bb:
            pts += [(bb[0], y), (bb[2] - 1, y)]
    hull = convex_hull(pts)
    # a box: an opaque photo whose silhouette fills its bounding rectangle; a figure render is see-through or ragged
    see_through = sum(transparent.histogram()[255:]) / (w * h)
    xs, ys = [p[0] for p in hull] or [0], [p[1] for p in hull] or [0]
    rect = max(1, (max(xs) - min(xs)) * (max(ys) - min(ys)))
    # measured on the catalog: boxes fill 0.89-0.95 of their rectangle with ~20% see-through margin, figures 0.67-0.89 with 36%+
    fill = polygon_area(hull) / rect if len(hull) >= 3 else 0
    is_box = fill > 0.88 and see_through < 0.3
    # the picture itself comes from the full-size photo. One with a transparent background already has a clean outline:
    # keep it. The hull (built after specks were filtered away, so it chops corner tips) is only for photos on white.
    fw, fh = full.size
    if see_through >= 0.02:
        alpha = full.getchannel("A")
    else:
        mask = Image.new("L", (fw, fh), 0)
        if len(hull) >= 3:
            ImageDraw.Draw(mask).polygon([(x * fw / w, y * fh / h) for x, y in hull], fill=255)
        alpha = mask.filter(ImageFilter.GaussianBlur(0.7))
    full.putalpha(alpha)
    img = full
    box = alpha.point(lambda v: 255 if v > 40 else 0).getbbox()
    if box:
        img = img.crop(box)
    # scale up as well as down: every box fills the same frame whatever the source photo's size
    k = min((HERO_W - 20) / img.width, (HERO_H - 20) / img.height)
    img = img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))), Image.LANCZOS)
    canvas = Image.new("RGBA", (HERO_W, HERO_H), (0, 0, 0, 0))
    canvas.alpha_composite(img, ((HERO_W - img.width) // 2, HERO_H - img.height - 10))
    out = io.BytesIO()
    canvas.save(out, format="WEBP", quality=90)
    return out.getvalue(), is_box


HERO_CACHE = {}
HERO_IS_BOX = {}


async def hero_prepare(photo_id):
    """Cut out one photo once; remembers whether it shows a box (memory + database)."""
    photo_id = first_photo_id(photo_id)
    if photo_id in HERO_IS_BOX and photo_id in HERO_CACHE:
        return HERO_IS_BOX[photo_id]
    data = await photo_cache_get("h5:" + photo_id)
    flag = await photo_cache_get("b5:" + photo_id)
    if data is None or flag is None:
        data, is_box = await asyncio.to_thread(hero_cutout_info, await telegram_photo_bytes(photo_id))
        flag = b"1" if is_box else b"0"
        await photo_cache_put("h5:" + photo_id, data)
        await photo_cache_put("b5:" + photo_id, flag)
    HERO_CACHE[photo_id] = data
    HERO_IS_BOX[photo_id] = bytes(flag) == b"1"
    return HERO_IS_BOX[photo_id]


async def hero_image_bytes(photo_id):
    photo_id = first_photo_id(photo_id)
    if photo_id not in HERO_CACHE:
        await hero_prepare(photo_id)
    return HERO_CACHE[photo_id]


@app.get("/api/photos/{photo_id}/hero.webp")
async def get_hero_photo(photo_id: str):
    try:
        data = await hero_image_bytes(photo_id)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"hero cutout failed for {photo_id[:12]}: {exc!r}")
        raise HTTPException(status_code=404, detail="Photo not available")
    return Response(content=data, media_type="image/webp", headers=PHOTO_HEADERS)


HERO_PRODUCTS = {"at": 0.0, "items": []}
HERO_SCAN = {"running": False}


async def hero_products():
    """Visible products with their photos, re-read at most once a minute."""
    if time.time() - HERO_PRODUCTS["at"] > 60:
        try:
            async with pool.acquire() as db:
                rows = await db.fetch("SELECT name, photo_id FROM products WHERE NOT COALESCE(hidden, FALSE) AND COALESCE(photo_id, '') <> ''")
            HERO_PRODUCTS["items"] = [(r["name"], [x.strip() for x in r["photo_id"].split(",") if x.strip()]) for r in rows]
            HERO_PRODUCTS["at"] = time.time()
        except Exception as exc:
            print(f"hero products query failed: {exc!r}")
    return HERO_PRODUCTS["items"]


def hero_box_choices(items):
    """(name, photo) for every product that has a photo already known to show a box."""
    out = []
    for name, photos in items:
        box = next((p for p in photos if HERO_IS_BOX.get(p)), None)
        if box:
            out.append((name, box))
    return out


async def hero_scan():
    """In the background, one photo at a time: find out which catalog photos show a box."""
    if HERO_SCAN["running"]:
        return
    HERO_SCAN["running"] = True
    try:
        for _, photos in await hero_products():
            for photo in photos:
                if photo in HERO_IS_BOX:
                    if HERO_IS_BOX[photo]:
                        break
                    continue
                try:
                    if await hero_prepare(photo):
                        break
                except Exception as exc:
                    HERO_IS_BOX[photo] = False
                    print(f"hero scan skipped {photo[:12]}: {exc!r}")
                await asyncio.sleep(0.5)
    finally:
        HERO_SCAN["running"] = False


INDEX_HTML = {"mtime": 0.0, "text": ""}
HERO_DEFAULTS = ("dexter-box.webp", "doom-box.webp", "coraline-box.webp")
HERO_IMG_RE = re.compile(r'<img class="hero-fig hero-fig-(\d)"[^>]*>')
HERO_CALLOUT_RE = re.compile(r'<span class="hero-callout hero-callout-(\d)">[^<]*</span>')


def with_opening_tab(page):
    """The menu gets its red tab only when the countdown ends: until then nothing on the site gives the page away."""
    if time.time() < MYSTERY_OPENS:
        return page
    return page.replace("<!--nav-opening-->", '<a href="/mystery" class="site-nav-link site-nav-accent">Мистери</a>', 1)


def render_index(picks):
    """index.html with three catalog figures already in the hero, so they show up with the page, not after it."""
    path = "static/index.html"
    mtime = os.path.getmtime(path)
    if mtime != INDEX_HTML["mtime"]:
        INDEX_HTML["text"] = open(path, encoding="utf-8").read()
        INDEX_HTML["mtime"] = mtime
    page = with_opening_tab(INDEX_HTML["text"])
    if len(picks) < 3:
        return page
    def img(mt):
        name, photo = picks[int(mt.group(1)) - 1]
        fallback = HERO_DEFAULTS[int(mt.group(1)) - 1]
        return (f'<img class="hero-fig hero-fig-{mt.group(1)}" src="/api/photos/{html_lib.escape(photo, quote=True)}/hero.webp?v={HERO_VERSION}" '
                f'alt="" width="{HERO_W}" height="{HERO_H}" fetchpriority="high" '
                f'onerror="this.onerror=null;this.src=\'/static/images/hero/{fallback}\'">')
    def callout(mt):
        return f'<span class="hero-callout hero-callout-{mt.group(1)}">{html_lib.escape(picks[int(mt.group(1)) - 1][0])}</span>'
    page = HERO_IMG_RE.sub(img, page)
    page = HERO_CALLOUT_RE.sub(callout, page)
    return page.replace('<div class="hero-collage" aria-hidden="true">', '<div class="hero-collage from-catalog" aria-hidden="true">', 1)


async def spa_index():
    items = await hero_products()
    if any(p not in HERO_IS_BOX for _, photos in items for p in photos) and not HERO_SCAN["running"]:
        asyncio.create_task(hero_scan())
    boxes = hero_box_choices(items)
    # only boxes; until three are known the page keeps its default boxes
    picks = _random.sample(boxes, 3) if len(boxes) >= 3 else []
    return Response(content=render_index(picks), media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/api/photos/{photo_id}/mail.jpg")
async def get_mail_photo(photo_id: str):
    data = await telegram_photo_bytes(photo_id)
    try:
        jpeg = await asyncio.to_thread(webp_to_mail_jpeg, data)
    except Exception:
        return Response(content=data, media_type="image/webp", headers=PHOTO_HEADERS)
    return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=604800"})


PHOTO_HEADERS = {"Cache-Control": "public, max-age=31536000, immutable"}  # a Telegram file id never changes content


async def photo_cache_get(key):
    try:
        async with pool.acquire() as db:
            return await db.fetchval("SELECT data FROM photo_cache WHERE key = $1", key)
    except Exception as exc:
        print(f"photo cache read failed: {exc!r}")
        return None


async def photo_cache_put(key, data):
    try:
        async with pool.acquire() as db:
            await db.execute("INSERT INTO photo_cache (key, data) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING", key, data)
    except Exception as exc:
        print(f"photo cache write failed: {exc!r}")


async def telegram_photo_bytes(photo_id):
    """Converted WebP of a stored photo: memory, then the database, then Telegram (once)."""
    photo_id = first_photo_id(photo_id)
    if photo_id in IMAGE_CACHE:
        return IMAGE_CACHE[photo_id]
    data = await photo_cache_get("p:" + photo_id)
    if data is None:
        if not BOT_TOKEN:
            raise HTTPException(status_code=500, detail="BOT_TOKEN not configured")
        try:
            async with httpx.AsyncClient(verify=SSL_VERIFY, timeout=httpx.Timeout(20.0, connect=8.0), headers=RELAY_HEADERS) as client:
                res = await client.get(f"{TELEGRAM_API}/bot{BOT_TOKEN}/getFile", params={"file_id": photo_id})
                info = res.json()
                if not info.get("ok"):
                    raise HTTPException(status_code=404, detail="Photo not found in Telegram")
                photo_res = await client.get(f"{TELEGRAM_API}/file/bot{BOT_TOKEN}/{info['result']['file_path']}")
        except HTTPException:
            raise
        except Exception as exc:
            print(f"Telegram photo fetch failed for {photo_id[:12]}: {exc!r}")
            raise HTTPException(status_code=504, detail="Photo storage did not answer")
        if photo_res.status_code != 200:
            raise HTTPException(status_code=404, detail="Failed to download photo")
        try:
            data = await asyncio.to_thread(convert_to_webp, photo_res.content)
        except Exception:
            data = photo_res.content
        await photo_cache_put("p:" + photo_id, data)
    if len(IMAGE_CACHE) >= CACHE_LIMIT:
        IMAGE_CACHE.clear()
    IMAGE_CACHE[photo_id] = data
    return data


@app.get("/api/photos/{photo_id}")
async def get_telegram_photo(photo_id: str):
    data = await telegram_photo_bytes(photo_id)
    kind = "image/webp" if data[:4] == b"RIFF" else "image/jpeg"
    return Response(content=data, media_type=kind, headers=PHOTO_HEADERS)

MAX_UPLOAD_BYTES = 30 * 1024 * 1024


def prepare_upload_image(content):
    """Any photo the admin picks (JPEG, PNG, WebP, HEIC from a Mac or iPhone) -> WebP, long edge <= 1600 px.
    Raises ValueError with a message for the admin when the file is not an image we can read."""
    try:
        img = Image.open(io.BytesIO(content))
        img.load()
    except Exception:
        raise ValueError("Не удалось прочитать фото. Подойдут JPG, PNG, WebP или HEIC; другой формат сохраните как JPG.")
    img = ImageOps.exif_transpose(img)  # phone photos keep their rotation in EXIF
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    if max(img.size) > 1600:
        img.thumbnail((1600, 1600), Image.LANCZOS)
    img = img.convert("RGBA" if has_alpha else "RGB")
    out_io = io.BytesIO()
    img.save(out_io, format="WEBP", quality=92, method=6)
    return out_io.getvalue()


@app.post("/api/upload_photo")
async def upload_photo(file: UploadFile = File(...), admin: dict = Depends(require_admin)):
    missing = [n for n, v in (("BOT_TOKEN", BOT_TOKEN), ("ADMIN_IDS", PHOTO_STORAGE_CHAT_ID or ADMIN_IDS)) if not v]
    if missing:
        raise HTTPException(status_code=500, detail=f"Загрузка фото не настроена на сервере: не задана переменная {', '.join(missing)}")

    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Фото больше 30 МБ, уменьшите его и попробуйте снова")
    try:
        content = await asyncio.to_thread(prepare_upload_image, content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        # a few MB to Telegram can take longer than httpx's default 5 s
        async with httpx.AsyncClient(verify=SSL_VERIFY, timeout=httpx.Timeout(60.0, connect=15.0), headers=RELAY_HEADERS) as client:
            # Sent as an opaque .bin on purpose: sendPhoto recompresses to 1280px JPEG, and a
            # .webp via sendDocument comes back as a sticker (no "document" key, may be shrunk).
            files = {"document": ("photo.bin", content, "application/octet-stream")}
            storage_chat = PHOTO_STORAGE_CHAT_ID or ADMIN_IDS[0]
            data = {"chat_id": storage_chat, "disable_notification": "true"}
            res = await client.post(f"{TELEGRAM_API}/bot{BOT_TOKEN}/sendDocument", data=data, files=files)
            res_data = res.json()
            if not res_data.get("ok"):
                raise HTTPException(status_code=502, detail=f"Telegram не принял фото: {res_data.get('description', 'неизвестная ошибка')}")
            message = res_data["result"]

            # In an admin's personal chat the storage message is deleted at once; a storage channel keeps it
            if not PHOTO_STORAGE_CHAT_ID:
                try:
                    await client.post(f"{TELEGRAM_API}/bot{BOT_TOKEN}/deleteMessage", json={"chat_id": storage_chat, "message_id": message["message_id"]})
                except Exception:
                    pass
    except HTTPException:
        raise
    except Exception as exc:
        print(f"photo upload to Telegram failed: {exc!r}")
        raise HTTPException(status_code=502, detail="Не удалось сохранить фото: хранилище не ответило. Попробуйте ещё раз через минуту.")

    if "document" not in message:
        raise HTTPException(status_code=500, detail="Telegram сохранил файл не как документ")
    return {"photo_id": message["document"]["file_id"]}


# Pages live at short addresses; old links to the files (search engines, the bank, messengers) keep working
CLEAN_PAGE_PATHS = {"index": "/", "privacy": "/privacy", "oferta": "/oferta", "returns": "/returns",
                    "mystery": "/mystery", "mystery_boxes": "/mystery"}


@app.get("/static/{page}.html")
async def clean_page_address(page: str):
    if page not in CLEAN_PAGE_PATHS:
        raise HTTPException(status_code=404, detail="Not found")
    return RedirectResponse(CLEAN_PAGE_PATHS[page], status_code=301)


# --- Static Files ---
app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/favicon.ico")
async def get_favicon_ico():
    return FileResponse("static/favicon.ico")

@app.get("/favicon.png")
async def get_favicon_png():
    return FileResponse("static/favicon.png")

@app.get("/apple-touch-icon.png")
async def get_apple_touch_icon():
    return FileResponse("static/apple-touch-icon.png")

@app.get("/robots.txt")
async def get_robots_txt():
    return FileResponse("static/robots.txt", media_type="text/plain")

@app.get("/sitemap.xml")
async def get_sitemap_xml():
    return FileResponse("static/sitemap.xml", media_type="application/xml")

@app.get("/privacy")
async def get_privacy():
    return FileResponse("static/privacy.html")

@app.get("/oferta")
async def get_oferta():
    return FileResponse("static/oferta.html")

@app.get("/returns")
async def get_returns():
    return FileResponse("static/returns.html")

# ======================= /mystery: a shared click counter =======================
# Clicks are added in memory and written to the database every few seconds as a difference: thousands of clicks
# must not mean thousands of writes on the small server, and two instances during a deploy do not overwrite each other.
MYSTERY_GOAL = 100000
MYSTERY_BOX_PRICE = 3650
MYSTERY_BOX_SLOTS = 30
MYSTERY_OPENS = datetime(2026, 11, 3, 17, 0, tzinfo=timezone(timedelta(hours=3))).timestamp()  # the countdown ends, the clicker opens
MYSTERY_KEY = "mystery_clicks_v2"  # a new key: everything clicked before the opening does not count
MYSTERY_RATE = 15       # clicks a second one address can add...
MYSTERY_BURST = 60      # ...with this much saved up
MYSTERY_HOURLY_CAP = 5000   # more than a person clicks in an hour, so one autoclicker cannot finish the goal alone
MYSTERY_MAX_BATCH = 50
MYSTERY = {"loaded": False, "base": 0, "pending": 0, "seen": 0.0}
MYSTERY_BUCKETS = {}
MYSTERY_TRAFFIC = {}   # address -> [(time, clicks sent, clicks counted)] for the last minute, for the admins' panel
MYSTERY_WINDOW = 60


def mystery_track(traffic, ip, sent, counted, now):
    rows = [r for r in traffic.get(ip, []) if now - r[0] < MYSTERY_WINDOW]
    rows.append((now, sent, counted))
    traffic[ip] = rows
    if len(traffic) > 20000:
        for key in [k for k, v in traffic.items() if now - v[-1][0] >= MYSTERY_WINDOW]:
            del traffic[key]


def mask_ip(ip):
    """Enough to tell addresses apart, not to identify a person."""
    if ":" in ip:
        return ":".join(ip.split(":")[:3]) + ":…"
    parts = ip.split(".")
    return ".".join(parts[:2] + ["x", parts[-1]]) if len(parts) == 4 else ip[:8] + "…"


def mystery_traffic_stats(traffic, now):
    people = []
    for ip, rows in traffic.items():
        rows = [r for r in rows if now - r[0] < MYSTERY_WINDOW]
        if rows:
            people.append({"address": mask_ip(ip), "sent": sum(r[1] for r in rows), "counted": sum(r[2] for r in rows)})
    people.sort(key=lambda p: p["counted"], reverse=True)
    counted = sum(p["counted"] for p in people)
    return {"window": MYSTERY_WINDOW, "addresses": len(people), "counted": counted, "per_second": round(counted / MYSTERY_WINDOW, 1),
            "limited": sum(1 for p in people if p["sent"] > p["counted"]), "top": people[:10]}


def mystery_allowed(buckets, ip, wanted, now):
    """How many of the wanted clicks this address may add now (a token bucket plus a cap per hour)."""
    hour = int(now // 3600)
    tokens, last, seen_hour, used = buckets.get(ip, (MYSTERY_BURST, now, hour, 0))
    tokens = min(MYSTERY_BURST, tokens + (now - last) * MYSTERY_RATE)
    if seen_hour != hour:
        used = 0
    allowed = int(min(tokens, wanted, MYSTERY_HOURLY_CAP - used))
    buckets[ip] = (tokens - allowed, now, hour, used + allowed)
    if len(buckets) > 20000:
        buckets.clear()
    return allowed


def mystery_room(count, goal, now, opens):
    """How many more clicks count: none before the opening or past the goal."""
    return 0 if now < opens else max(0, goal - count)


async def mystery_load():
    if MYSTERY["loaded"]:
        return
    async with pool.acquire() as db:
        MYSTERY["base"] = await db.fetchval("SELECT value FROM site_counters WHERE key = $1", MYSTERY_KEY) or 0
    MYSTERY["loaded"] = True


async def mystery_flush():
    """Write the pending clicks; also picks up what another instance wrote."""
    if not pool or not MYSTERY["loaded"]:
        return
    delta = MYSTERY["pending"]
    try:
        async with pool.acquire() as db:
            MYSTERY["base"] = await db.fetchval(
                "INSERT INTO site_counters (key, value) VALUES ($1, LEAST($2::bigint, $3::bigint)) "
                "ON CONFLICT (key) DO UPDATE SET value = LEAST(site_counters.value + $2::bigint, $3::bigint) RETURNING value",
                MYSTERY_KEY, delta, MYSTERY_GOAL)
            MYSTERY["pending"] -= delta
            if MYSTERY["base"] >= MYSTERY_GOAL:
                first = await db.fetchval(
                    "INSERT INTO site_counters (key, value) VALUES ('mystery_announced', 1) ON CONFLICT (key) DO NOTHING RETURNING key")
                if first:
                    await notify_admins(f"🎯 /mystery: цель достигнута, {MYSTERY_GOAL} кликов! Пора публиковать информацию в канале.")
    except Exception as exc:
        print(f"mystery flush failed: {exc!r}")


async def mystery_flush_loop():
    """Touches the database only while the page is being used, so an idle site lets it sleep."""
    while True:
        await asyncio.sleep(5)
        watched = MYSTERY["loaded"] and MYSTERY["base"] < MYSTERY_GOAL and time.time() - MYSTERY["seen"] < 30
        if MYSTERY["pending"] or watched:
            await mystery_flush()


def mystery_state():
    now = time.time()
    count = min(MYSTERY_GOAL, MYSTERY["base"] + MYSTERY["pending"])
    return {"count": count, "goal": MYSTERY_GOAL, "opens": MYSTERY_OPENS, "now": now,
            "open": now >= MYSTERY_OPENS, "reached": count >= MYSTERY_GOAL}


class MysteryClickIn(BaseModel):
    n: int = 1


@app.get("/api/mystery")
async def mystery_get():
    # the countdown needs no database, so waiting visitors do not keep it awake
    if time.time() >= MYSTERY_OPENS:
        await mystery_load()
        MYSTERY["seen"] = time.time()
    return Response(content=json.dumps(mystery_state()), media_type="application/json", headers={"Cache-Control": "no-store"})


@app.post("/api/mystery/click")
async def mystery_click(request: Request, body: MysteryClickIn):
    now = time.time()
    if now < MYSTERY_OPENS:
        return Response(content=json.dumps(mystery_state()), media_type="application/json", headers={"Cache-Control": "no-store"})
    await mystery_load()
    MYSTERY["seen"] = now
    wanted = max(0, min(MYSTERY_MAX_BATCH, body.n))
    count = MYSTERY["base"] + MYSTERY["pending"]
    wanted = min(wanted, mystery_room(count, MYSTERY_GOAL, now, MYSTERY_OPENS))
    ip = client_ip(request)
    counted = mystery_allowed(MYSTERY_BUCKETS, ip, wanted, now)
    MYSTERY["pending"] += counted
    mystery_track(MYSTERY_TRAFFIC, ip, max(0, body.n), counted, now)
    return Response(content=json.dumps(mystery_state()), media_type="application/json", headers={"Cache-Control": "no-store"})


MYSTERY_LOGOS = {}


def has_transparent_corner(data):
    """A logo on a transparent background: it is shown whole, while a photo fills its cell."""
    img = Image.open(io.BytesIO(data))
    if "A" not in img.getbands() and "transparency" not in img.info:
        return False
    img = img.convert("RGBA")
    w, h = img.size
    return any(img.getpixel(xy)[3] < 200 for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)))


async def mystery_is_logo(photo_id):
    # decided here, not in the browser: some phone browsers do not let a page read its pictures
    if photo_id not in MYSTERY_LOGOS:
        try:
            MYSTERY_LOGOS[photo_id] = await asyncio.to_thread(has_transparent_corner, await telegram_photo_bytes(photo_id))
        except Exception as exc:
            print(f"mystery logo check failed for {photo_id[:12]}: {exc!r}")
            return False
    return MYSTERY_LOGOS[photo_id]


MSK = timezone(timedelta(hours=3))
MYSTERY_DROP_DEFAULT = datetime(2026, 11, 22, 18, 0, tzinfo=MSK)


def mystery_drop_payload(row):
    """The drop as the page needs it: the moment (ISO, Moscow time), whether buyers see it, the product link."""
    at = (row["drop_at"] if row and row["drop_at"] else MYSTERY_DROP_DEFAULT).astimezone(MSK)
    return {"at": at.isoformat(), "public": bool(row and row["public"]), "buy_url": (row["buy_url"] if row else "") or ""}


async def mystery_boxes_data(admin=False):
    async with pool.acquire() as db:
        rows = await db.fetch("SELECT slot, photo_id FROM mystery_cells ORDER BY slot")
        drop_row = await db.fetchrow("SELECT drop_at, public, buy_url FROM mystery_drop WHERE id = 1")
    rows = [r for r in rows if 1 <= r["slot"] <= MYSTERY_BOX_SLOTS]
    logos = await asyncio.gather(*(mystery_is_logo(r["photo_id"]) for r in rows))
    drop = mystery_drop_payload(drop_row)
    return {"price": MYSTERY_BOX_PRICE, "total": MYSTERY_BOX_SLOTS, "reached": mystery_state()["reached"],
            # buyers see the drop only after an admin turns it on
            "drop": drop if admin or drop["public"] else None,
            "cells": [{"slot": r["slot"], "photo": r["photo_id"], "logo": logo} for r, logo in zip(rows, logos)]}


async def mystery_goal_reached():
    if time.time() < MYSTERY_OPENS:
        return False
    await mystery_load()
    return mystery_state()["reached"]


@app.get("/api/mystery/boxes")
async def mystery_boxes():
    if not await mystery_goal_reached():
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=json.dumps(await mystery_boxes_data()), media_type="application/json", headers={"Cache-Control": "no-store"})


MYSTERY_PASS_COOKIE = "mystery_pass"
MYSTERY_PASS_SCOPE = "mystery_boxes"


def mystery_pass_ok(request):
    """A page opened by a link carries no Bearer token, so an admin gets this cookie; it is good for nothing but the page."""
    try:
        payload = jwt.decode(request.cookies.get(MYSTERY_PASS_COOKIE, ""), SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        return False
    return payload.get("scope") == MYSTERY_PASS_SCOPE


@app.get("/api/mystery/admin/traffic")
async def mystery_admin_traffic(admin: dict = Depends(require_admin)):
    return mystery_traffic_stats(MYSTERY_TRAFFIC, time.time())


@app.get("/api/mystery/admin/boxes")
async def mystery_admin_boxes(response: Response, admin: dict = Depends(require_admin)):
    await mystery_goal_reached()
    response.set_cookie(MYSTERY_PASS_COOKIE, create_access_token({"scope": MYSTERY_PASS_SCOPE}), max_age=12 * 3600,
                        path="/mystery", httponly=True, secure=True, samesite="lax")
    return await mystery_boxes_data(admin=True)


class MysteryDropIn(BaseModel):
    at: str            # "2026-11-22T18:00", Moscow time
    public: bool = False
    buy_url: str = ""


def clean_drop(body):
    try:
        at = datetime.fromisoformat(body.at.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="Укажите дату и время дропа")
    at = at if at.tzinfo else at.replace(tzinfo=MSK)
    url = body.buy_url.strip()
    if url and not (url.startswith("/") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail="Ссылка на товар должна начинаться с https:// или /")
    return at, url[:500]


@app.put("/api/mystery/admin/drop")
async def mystery_set_drop(body: MysteryDropIn, admin: dict = Depends(require_admin)):
    at, url = clean_drop(body)
    async with pool.acquire() as db:
        await db.execute(
            "INSERT INTO mystery_drop (id, drop_at, public, buy_url) VALUES (1, $1, $2, $3) "
            "ON CONFLICT (id) DO UPDATE SET drop_at = $1, public = $2, buy_url = $3", at, body.public, url)
        row = await db.fetchrow("SELECT drop_at, public, buy_url FROM mystery_drop WHERE id = 1")
    return mystery_drop_payload(row)


class MysteryCellIn(BaseModel):
    photo_id: str


def mystery_check_slot(slot):
    if not 1 <= slot <= MYSTERY_BOX_SLOTS:
        raise HTTPException(status_code=404, detail="Такой ячейки нет")


@app.put("/api/mystery/admin/cells/{slot}")
async def mystery_set_cell(slot: int, body: MysteryCellIn, admin: dict = Depends(require_admin)):
    mystery_check_slot(slot)
    photo_id = body.photo_id.strip()
    if not photo_id:
        raise HTTPException(status_code=400, detail="Нет фото")
    async with pool.acquire() as db:
        await db.execute("INSERT INTO mystery_cells (slot, photo_id) VALUES ($1, $2) "
                         "ON CONFLICT (slot) DO UPDATE SET photo_id = EXCLUDED.photo_id", slot, photo_id)
    return {"status": "success", "logo": await mystery_is_logo(photo_id)}


@app.delete("/api/mystery/admin/cells/{slot}")
async def mystery_clear_cell(slot: int, admin: dict = Depends(require_admin)):
    mystery_check_slot(slot)
    async with pool.acquire() as db:
        await db.execute("DELETE FROM mystery_cells WHERE slot = $1", slot)
    return {"status": "success"}


# Reachable only by its direct link: not in the menu, the catalog or the sitemap
@app.get("/mystery")
async def get_mystery():
    try:
        reached = await mystery_goal_reached()
    except Exception as exc:
        print(f"mystery state failed: {exc!r}")
        reached = False
    return FileResponse("static/mystery_boxes.html" if reached else "static/mystery.html")


# The admins fill the cells here before the goal is reached; nobody else gets this page until then
@app.get("/mystery/boxes")
async def get_mystery_boxes(request: Request):
    try:
        reached = await mystery_goal_reached()
    except Exception as exc:
        print(f"mystery state failed: {exc!r}")
        reached = False
    if not reached and not mystery_pass_ok(request):
        return RedirectResponse("/mystery", status_code=302, headers={"Cache-Control": "no-store"})
    return FileResponse("static/mystery_boxes.html", headers={"Cache-Control": "no-store"})

@app.get("/")
async def root():
    return await spa_index()

# SPA client-side routes — serve index.html for frontend navigation
@app.get("/catalog")
async def spa_catalog():
    return await spa_index()

@app.get("/orders")
async def spa_orders():
    return await spa_index()

@app.get("/archive")
async def spa_archive():
    return await spa_index()

@app.get("/accounting")
async def spa_accounting():
    return await spa_index()

@app.get("/products")
async def spa_products():
    return await spa_index()


@app.get("/purchases")
@app.get("/promocodes")
@app.get("/site-promos")
async def spa_admin_registers():
    return await spa_index()

@app.get("/clients")
async def spa_clients():
    return await spa_index()

