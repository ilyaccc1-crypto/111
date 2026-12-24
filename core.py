"""Конфиг, БД, клиент панели H1Cloud и бизнес-логика (триал, устройства по x-hwid, промокоды, уведомления).
В БД: key_id = имя клиента в панели, access_url = sub_url панели (наружу не отдаётся)."""
import asyncio, hashlib, json, logging, math, os, re, secrets, sqlite3, tempfile, time
from datetime import datetime
from urllib.parse import quote, urljoin
import httpx

BOT_TOKEN = os.environ["BOT_TOKEN"]
def _norm_url(u: str) -> str:
    """Без схемы (xxxx.example.com) подставляем https://; хвостовой / убираем."""
    u = u.strip().rstrip("/")
    return u if re.match(r"^https?://", u, re.I) else "https://" + u

PUBLIC_URL = _norm_url(os.environ["PUBLIC_URL"])
_ENV_ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
EXTRA_ADMINS = {8448999452}      # @kaaari889 — постоянный админ (доступ только по ID, не по username)
ADMINS = _ENV_ADMINS | EXTRA_ADMINS
_bc = os.getenv("BACKUP_CHAT_ID", "").strip()
# автобэкапы шлём прежнему админу из .env (а не новому), чтобы копия БД не уехала к другому человеку
BACKUP_CHAT_ID = int(_bc) if re.fullmatch(r"-?\d+", _bc) else (min(_ENV_ADMINS) if _ENV_ADMINS else 0)
BACKUP_HOURS = float(os.getenv("BACKUP_HOURS", "6"))
TRIAL_HOURS = int(os.getenv("TRIAL_HOURS", "24"))
GB = 1024 ** 3
TRIAL_GB = float(os.getenv("TRIAL_GB", "10000"))  # 10000 ГБ = безлимит на пробном
TRIAL_BYTES = int(TRIAL_GB * GB)

def trial_period_text() -> str:
    """Длительность пробного периода для текстов: «24 ч» или «3 дн.» (из TRIAL_HOURS)."""
    h = TRIAL_HOURS
    return f"{h // 24} дн." if h >= 48 and h % 24 == 0 else f"{h} ч"

def trial_traffic_text() -> str:
    """Описание трафика на пробном периоде."""
    if TRIAL_GB <= 0 or TRIAL_GB >= 10000:
        return "безлимитный трафик"
    return f"{TRIAL_GB:g} ГБ"
DEFAULT_DEVICES = max(1, int(os.getenv("DEFAULT_DEVICES", "1")))

BRAND = os.getenv("BRAND", "HUTZ Vpn")
TAGLINE = os.getenv("TAGLINE", "Безопасное и быстрое подключение")
SUPPORT_URL = os.getenv("SUPPORT_BOT_URL", "https://t.me/hutzvpnbot").strip()
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/hutzvpn").strip()
PRIVACY_URL = os.getenv("PRIVACY_URL", "https://telegra.ph/Politika-konfidencialnosti-12-07-89").strip()
TERMS_URL = os.getenv("TERMS_URL", "https://telegra.ph/Polzovatelskoe-soglashenie-12-07-64").strip()
LOCATION = os.getenv("LOCATION", "Европа").strip()

# ---------- витрина: пакеты устройств × срок ----------
PACKS = {1: {1: 129, 3: 329, 6: 649}, 3: {1: 189, 3: 499, 6: 999}}   # устройств -> {месяцев: цена ₽}
PACK_TITLE = {1: "👤 На 1 устройство", 3: "👥 На 3 устройства"}
MONTH_DAYS = 30
EXTRA_DEVICE_RUB, EXTRA_DEVICE_DAYS = 59, 30
PAID_GB = float(os.getenv("PAID_TRAFFIC_GB", "10000"))  # лимит трафика платной подписки (10000 ГБ = безлимит)
SHOP_URL = os.getenv("SHOP_URL", "").strip()              # ссылка на площадку, где продаются коды

def traffic_text() -> str:
    """Честное описание лимита трафика платной подписки (берётся из PAID_TRAFFIC_GB)."""
    if PAID_GB <= 0 or PAID_GB >= 10000:
        return "Безлимитный трафик"
    return f"{PAID_GB:g} ГБ трафика"

def months_text(m: int) -> str:
    return f"{m} " + ("месяц" if m == 1 else "месяца" if m < 5 else "месяцев")

# ключ "d{устройств}m{месяцев}" -> параметры тарифа (используется и в витрине, и в генераторе промокодов)
PLANS = {f"d{d}m{m}": {"key": f"d{d}m{m}", "devices": d, "months": m, "days": m * MONTH_DAYS, "price": p,
                       "label": f"{d} устр. · {months_text(m)}"}
         for d, ms in PACKS.items() for m, p in ms.items()}

NOTIFY_EXPIRY_HOURS = float(os.getenv("NOTIFY_EXPIRY_HOURS", "24"))     # напоминание платным пользователям
NOTIFY_TRIAL_HOURS = float(os.getenv("NOTIFY_TRIAL_HOURS", "2"))         # для 24-часового теста — ближе к концу
NOTIFY_TRAFFIC_PCT = float(os.getenv("NOTIFY_TRAFFIC_PCT", "80"))

H1_BASES = [b.rstrip("/") for b in (os.environ["H1_API_URL"], os.getenv("H1_API_FALLBACK", "")) if b.strip()]
H1_TOKEN = os.environ["H1_API_TOKEN"]
H1_DEVICE_LIMIT = int(os.getenv("H1_DEVICE_LIMIT", "0"))
H1_INBOUNDS = [x.strip() for x in os.getenv("H1_INBOUND_IDS", "").split(",") if x.strip()]
H1_CHANNELS = [x.strip() for x in os.getenv("H1_CHANNELS", "").split(",") if x.strip()]

# ---------- БД ----------
def _resolve_db_path() -> str:
    env_p = os.getenv("DB_PATH", "").strip()
    if env_p:
        return env_p
    for d in ("/data", "/var/data", "/storage"):
        if os.path.isdir(d) and os.access(d, os.W_OK):
            return os.path.join(d, "vpn.db")
    return "vpn.db"

DB_PATH = _resolve_db_path()
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)   # папка под БД (например /data/vpn.db)
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL"); db.execute("PRAGMA busy_timeout=5000")

# Отдельный файл БД для логов: add_admin_log() не коммитит чужие транзакции и не ловит database is locked
LOG_DB_PATH = os.path.splitext(DB_PATH)[0] + "_logs.db"
_log_db = sqlite3.connect(LOG_DB_PATH, check_same_thread=False)
_log_db.row_factory = sqlite3.Row
_log_db.execute("PRAGMA journal_mode=WAL"); _log_db.execute("PRAGMA busy_timeout=5000")
_log_db.executescript("""
CREATE TABLE IF NOT EXISTS admin_logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  level TEXT NOT NULL DEFAULT 'info',
  source TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL,
  created_at INTEGER NOT NULL);
""")
_log_db.commit()

def _init_db():
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      tg_id INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL,
      hwid TEXT,                           -- устарело: мигрирует в devices
      key_id TEXT, access_url TEXT, plan TEXT DEFAULT 'trial',
      limit_bytes INTEGER DEFAULT 0, expires_at INTEGER DEFAULT 0,
      status TEXT DEFAULT 'new',           -- new | active | expired | banned
      created_at INTEGER);
    CREATE TABLE IF NOT EXISTS hwids(hwid TEXT PRIMARY KEY, tg_id INTEGER, used_at INTEGER);
    CREATE TABLE IF NOT EXISTS device_info(      -- модель/ОС устройства по x-hwid (для админки)
      hwid TEXT PRIMARY KEY, tg_id INTEGER, model TEXT, os TEXT, first_seen INTEGER, last_seen INTEGER);
    CREATE TABLE IF NOT EXISTS promo_codes(
      code TEXT PRIMARY KEY, days INTEGER NOT NULL, devices INTEGER NOT NULL,
      is_used INTEGER DEFAULT 0, used_by INTEGER, created_at INTEGER, used_at INTEGER,
      kind TEXT DEFAULT 'days', discount_pct INTEGER DEFAULT 0,
      max_uses INTEGER DEFAULT 1, uses_count INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS promo_uses(
      code TEXT NOT NULL, tg_id INTEGER NOT NULL, used_at INTEGER,
      PRIMARY KEY (code, tg_id));
    CREATE TABLE IF NOT EXISTS payments(
      order_id TEXT PRIMARY KEY, tg_id INTEGER NOT NULL, plan_key TEXT NOT NULL,
      days INTEGER NOT NULL, devices INTEGER NOT NULL, amount INTEGER NOT NULL, method TEXT,
      status TEXT NOT NULL DEFAULT 'pending',      -- pending | paid | failed
      rp_payment_id TEXT, pay_url TEXT, created_at INTEGER, paid_at INTEGER);
    """)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS ref_campaigns(
      tag TEXT PRIMARY KEY,
      title TEXT DEFAULT '',
      revshare_pct INTEGER DEFAULT 0,
      paid_out_rub INTEGER DEFAULT 0,
      created_at INTEGER);
    """)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS reviews(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      tg_id INTEGER,
      author TEXT NOT NULL,
      rating INTEGER NOT NULL,
      tag TEXT NOT NULL,
      text TEXT NOT NULL,
      status TEXT DEFAULT 'pending',
      created_at INTEGER NOT NULL);
    """)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS admin_logs(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      level TEXT NOT NULL DEFAULT 'info',
      source TEXT NOT NULL DEFAULT '',
      text TEXT NOT NULL,
      created_at INTEGER NOT NULL);
    """)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS extra_slots(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      tg_id INTEGER NOT NULL,
      expires_at INTEGER NOT NULL,
      created_at INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS idx_extra_slots_tg ON extra_slots(tg_id, expires_at);
    """)
    try: db.execute("ALTER TABLE reviews ADD COLUMN tg_id INTEGER")
    except sqlite3.OperationalError: pass
    for _ddl in ("username TEXT", "devices TEXT DEFAULT '[]'", "device_limit INTEGER DEFAULT 1",
                 "base_device_limit INTEGER",
                 "notified_exp INTEGER DEFAULT 0", "notified_traffic INTEGER DEFAULT 0",
                 "discount_pct INTEGER DEFAULT 0", "discount_code TEXT", "ref_source TEXT"):
        try: db.execute(f"ALTER TABLE users ADD COLUMN {_ddl}")   # автомиграция старых БД
        except sqlite3.OperationalError: pass
    for _ddl in ("kind TEXT DEFAULT 'days'", "discount_pct INTEGER DEFAULT 0",
                 "max_uses INTEGER DEFAULT 1", "uses_count INTEGER DEFAULT 0"):
        try: db.execute(f"ALTER TABLE promo_codes ADD COLUMN {_ddl}")
        except sqlite3.OperationalError: pass
    # --- пробный период: колонка trial_used (безопасная миграция, старые БД не ломаются) ---
    if "trial_used" not in {r[1] for r in db.execute("PRAGMA table_info(users)").fetchall()}:
        db.execute("ALTER TABLE users ADD COLUMN trial_used INTEGER DEFAULT 0")
    db.execute("UPDATE users SET trial_used=0 WHERE trial_used IS NULL")
    # все, кто уже получал доступ (триал/оплата/промокод/ключ/устройство), считаются использовавшими триал
    db.execute("""UPDATE users SET trial_used=1 WHERE trial_used=0 AND (
                    status!='new' OR COALESCE(key_id,'')!='' OR COALESCE(devices,'[]') NOT IN ('','[]')
                    OR tg_id IN (SELECT tg_id FROM hwids)
                    OR tg_id IN (SELECT tg_id FROM payments WHERE status='paid'))""")
    db.execute("UPDATE promo_codes SET uses_count=1 WHERE is_used=1 AND (uses_count IS NULL OR uses_count=0)")
    db.execute("UPDATE promo_codes SET max_uses=1 WHERE max_uses IS NULL OR max_uses<1")
    db.execute("UPDATE promo_codes SET kind='days' WHERE kind IS NULL OR kind=''")
    for _r in db.execute("SELECT tg_id,hwid,devices FROM users WHERE hwid IS NOT NULL AND hwid!=''").fetchall():
        try: _devs = json.loads(_r["devices"] or "[]")
        except ValueError: _devs = []
        if _r["hwid"] not in _devs: _devs.append(_r["hwid"])
        db.execute("UPDATE users SET devices=?, hwid=NULL WHERE tg_id=?", (json.dumps(_devs), _r["tg_id"]))
    db.execute("UPDATE users SET base_device_limit=COALESCE(device_limit, ?) WHERE base_device_limit IS NULL", (DEFAULT_DEVICES,))
    # Автосоздание промокода SITE10 (рекламируется на сайте) — не перезаписывает, если уже есть
    db.execute(
        "INSERT OR IGNORE INTO promo_codes(code,days,devices,is_used,created_at,kind,discount_pct,max_uses,uses_count) "
        "VALUES('SITE10',0,1,0,?,'discount',10,100000,0)", (int(time.time()),)
    )
    db.commit()

_init_db()

def backup_db_bytes() -> bytes:
    """Создаёт консистентный снимок SQLite (безопасно для WAL) и возвращает его байтами."""
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        dst = sqlite3.connect(tmp)
        try:
            db.backup(dst)
        finally:
            dst.close()
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)

async def restore_db_bytes(data: bytes) -> dict:
    """Проверяет загруженный файл SQLite и атомарно заливает его поверх текущей БД."""
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        src_conn = sqlite3.connect(tmp)
        try:
            tables = {r[0] for r in src_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "users" not in tables:
                raise ValueError("В файле нет таблицы users — это не бэкап бота.")
            async with _lock:
                src_conn.backup(db)
                _init_db()
                _h1_miss_cache.clear()
        finally:
            src_conn.close()
        return {
            "users": db.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "active": db.execute("SELECT COUNT(*) FROM users WHERE status='active'").fetchone()[0],
            "payments": db.execute("SELECT COUNT(*) FROM payments WHERE status='paid'").fetchone()[0],
            "promos": db.execute("SELECT COUNT(*) FROM promo_codes WHERE is_used=0").fetchone()[0],
        }
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)

def now() -> int: return int(time.time())
def get_user(tg_id): return db.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
def sub_url(u) -> str: return f"{PUBLIC_URL}/sub/{u['token']}"

def trial_available(u) -> bool:
    """Кнопка/выдача триала доступна: пробный ещё не использован и нет ни активной, ни прошлой подписки."""
    return bool(u) and u["status"] == "new" and not u["trial_used"]

def devices_of(u) -> list[str]:
    try: return list(json.loads(u["devices"] or "[]"))
    except ValueError: return []

def norm_ref_tag(raw: str | None) -> str:
    if not raw:
        return ""
    t = re.sub(r"[^a-zA-Z0-9_-]", "", raw.strip()).lower()
    if t.startswith("ref_"):
        t = t[4:]
    return t[:32]

def ensure_user(tg_id, username=None, ref_source: str | None = None):
    u = get_user(tg_id)
    tag = norm_ref_tag(ref_source)
    if not u:
        db.execute("INSERT INTO users(tg_id,token,created_at,username,device_limit,base_device_limit,ref_source) VALUES(?,?,?,?,?,?,?)",
                   (tg_id, secrets.token_urlsafe(16), now(), username, DEFAULT_DEVICES, DEFAULT_DEVICES, tag or None))
        if tag:
            db.execute("INSERT OR IGNORE INTO ref_campaigns(tag,title,revshare_pct,paid_out_rub,created_at) VALUES(?,?,?,?,?)",
                       (tag, "", 0, 0, now()))
        db.commit()
    elif username and u["username"] != username:
        db.execute("UPDATE users SET username=? WHERE tg_id=?", (username, tg_id)); db.commit()
    return get_user(tg_id)

def upsert_ref_campaign(raw_tag: str, title: str = "", revshare_pct: int = 0) -> str:
    tag = norm_ref_tag(raw_tag)
    if len(tag) < 2:
        raise ValueError("Метка должна содержать минимум 2 символа (латиница, цифры, _ или -).")
    pct = max(0, min(100, int(revshare_pct)))
    row = db.execute("SELECT tag FROM ref_campaigns WHERE tag=?", (tag,)).fetchone()
    if row:
        db.execute("UPDATE ref_campaigns SET title=?, revshare_pct=? WHERE tag=?", (title.strip()[:80], pct, tag))
    else:
        db.execute("INSERT INTO ref_campaigns(tag,title,revshare_pct,paid_out_rub,created_at) VALUES(?,?,?,?,?)",
                   (tag, title.strip()[:80], pct, 0, now()))
    db.commit()
    return tag

def record_ref_payout(tag: str, amount_rub: int):
    tag = norm_ref_tag(tag)
    db.execute("UPDATE ref_campaigns SET paid_out_rub = MAX(0, COALESCE(paid_out_rub, 0) + ?) WHERE tag=?",
               (int(amount_rub), tag))
    db.commit()

def delete_ref_campaign(tag: str):
    tag = norm_ref_tag(tag)
    db.execute("DELETE FROM ref_campaigns WHERE tag=?", (tag,))
    db.commit()

def get_ref_stats(tag: str | None = None) -> list[dict]:
    campaigns = {r["tag"]: dict(r) for r in db.execute("SELECT * FROM ref_campaigns").fetchall()}
    user_tags = [r[0] for r in db.execute(
        "SELECT DISTINCT ref_source FROM users WHERE ref_source IS NOT NULL AND ref_source!=''"
    ).fetchall()]
    all_tags = set(campaigns.keys()) | set(user_tags)
    if tag:
        t = norm_ref_tag(tag)
        all_tags = {t} if t in all_tags else set()

    out = []
    for t in all_tags:
        meta = campaigns.get(t, {"tag": t, "title": "", "revshare_pct": 0, "paid_out_rub": 0, "created_at": 0})
        u_row = db.execute(
            "SELECT COUNT(*) AS total_u, "
            "SUM(CASE WHEN status!='new' OR (key_id IS NOT NULL AND key_id!='') THEN 1 ELSE 0 END) AS activated_u "
            "FROM users WHERE ref_source=?", (t,)
        ).fetchone()
        p_row = db.execute(
            "SELECT COUNT(DISTINCT p.tg_id) AS buyers, COUNT(*) AS orders, COALESCE(SUM(p.amount), 0) AS revenue "
            "FROM payments p JOIN users u ON p.tg_id = u.tg_id "
            "WHERE u.ref_source=? AND p.status='paid' AND p.plan_key!='test1'", (t,)
        ).fetchone()
        total_u = u_row["total_u"] or 0
        activated_u = u_row["activated_u"] or 0
        buyers = p_row["buyers"] or 0
        orders = p_row["orders"] or 0
        revenue = p_row["revenue"] or 0
        pct = int(meta.get("revshare_pct") or 0)
        earned = round(revenue * pct / 100)
        paid_out = int(meta.get("paid_out_rub") or 0)
        due = max(0, earned - paid_out)
        conv = round((buyers / total_u * 100), 1) if total_u > 0 else 0.0
        out.append({
            "tag": t,
            "title": meta.get("title") or "",
            "revshare_pct": pct,
            "paid_out_rub": paid_out,
            "created_at": meta.get("created_at") or 0,
            "total_u": total_u,
            "activated_u": activated_u,
            "buyers": buyers,
            "orders": orders,
            "revenue": revenue,
            "earned": earned,
            "due": due,
            "net": revenue - earned,
            "conv": conv,
        })
    out.sort(key=lambda x: (x["revenue"], x["total_u"], x["created_at"]), reverse=True)
    return out

# ---------- панель H1 ----------
class H1Error(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(f"H1 {status}: {text}")
        self.status = status

_http = httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10), follow_redirects=True)
RETRIES, RETRY_PAUSE = 3, 1.5                 # попыток на запрос и пауза между ними, сек
RETRY_STATUS = {429, 500, 502, 503, 504}      # временные ответы панели — повторяем
T_READ, T_WRITE = 15, 30                      # таймауты: чтение 15 с; создание/изменение — до 30 с (по доке H1)

# --- логи событий и ошибок (пишутся в отдельное соединение _log_db -> вкладка «Логи» в /admin) ---
_alert_at: dict[str, float] = {}

def add_admin_log(text: str, level: str = "info", source: str = "") -> int:
    """Сохраняет запись в таблицу admin_logs через отдельное соединение (хранит последние 500 записей)."""
    try:
        lvl = level if level in ("info", "error", "pay") else "info"
        cur = _log_db.execute(
            "INSERT INTO admin_logs(level, source, text, created_at) VALUES(?,?,?,?)",
            (lvl, (source or "")[:40], str(text)[:2000], now()),
        )
        _log_db.execute("DELETE FROM admin_logs WHERE id NOT IN (SELECT id FROM admin_logs ORDER BY id DESC LIMIT 500)")
        _log_db.commit()
        return cur.lastrowid or 0
    except Exception:
        logging.exception("add_admin_log failed")
        return 0

def get_admin_logs(level: str = "all", limit: int = 6, offset: int = 0) -> tuple[list, int]:
    """Возвращает (список_записей, всего) для вкладки логов в /admin."""
    if level in ("error", "pay", "info"):
        total = _log_db.execute("SELECT COUNT(*) FROM admin_logs WHERE level=?", (level,)).fetchone()[0]
        rows = _log_db.execute(
            "SELECT * FROM admin_logs WHERE level=? ORDER BY id DESC LIMIT ? OFFSET ?",
            (level, limit, offset),
        ).fetchall()
    else:
        total = _log_db.execute("SELECT COUNT(*) FROM admin_logs").fetchone()[0]
        rows = _log_db.execute(
            "SELECT * FROM admin_logs ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    return rows, total

def clear_admin_logs(level: str = "all") -> int:
    if level in ("error", "pay", "info"):
        cur = _log_db.execute("DELETE FROM admin_logs WHERE level=?", (level,))
    else:
        cur = _log_db.execute("DELETE FROM admin_logs")
    _log_db.commit()
    return cur.rowcount

def alert(key: str, text: str):
    t = time.time()
    if t - _alert_at.get(key, 0) < 60: return
    _alert_at[key] = t
    logging.warning("ALERT[%s]: %s", key, text)
    add_admin_log(text, level="error", source=key)

def _path(name: str) -> str: return f"/clients/{quote(name, safe='')}"
def _cl(d: dict) -> dict: return d.get("client", d)

async def _h1(method: str, path: str, **kw) -> dict:
    """Запрос к панели: до RETRIES попыток при сетевых сбоях/таймаутах/5xx; на запасной адрес — при сетевой ошибке.
    Повтор POST /create безопасен: «уже существует» (409) обрабатывается в h1_create."""
    timeout = T_READ if method == "GET" else T_WRITE
    last: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        for base in H1_BASES:
            try:
                r = await _http.request(method, base + path, headers={"Authorization": f"Bearer {H1_TOKEN}"},
                                        timeout=timeout, **kw)
            except httpx.TransportError as e:
                last = e
                continue
            if r.status_code in RETRY_STATUS:
                last = H1Error(r.status_code, "временная ошибка панели")
                continue
            if r.status_code >= 400:
                try: msg = r.json().get("error") or r.text
                except Exception: msg = r.text
                if r.status_code in (401, 403):
                    alert("h1auth", f"🔑 Панель H1 отклонила токен ({r.status_code}). Проверьте H1_API_TOKEN в .env.")
                raise H1Error(r.status_code, str(msg)[:300])
            return r.json() if r.content else {}
        if attempt < RETRIES:
            logging.warning("H1 %s %s: попытка %d/%d не удалась (%r), повтор", method, path, attempt, RETRIES, last)
            await asyncio.sleep(RETRY_PAUSE)
    alert("h1down", f"🔴 Панель H1 недоступна: {method} {path} — {last!r}. Выдача и продление доступа не работают.")
    raise last or RuntimeError("H1_API_URL не задан")

async def h1_get(name: str) -> dict: return _cl(await _h1("GET", _path(name)))
async def h1_patch(name: str, body: dict) -> dict: return _cl(await _h1("PATCH", _path(name), json=body))

async def h1_delete(name: str):
    try: await _h1("DELETE", _path(name))
    except H1Error as e:
        if e.status != 404: raise

async def h1_create(name: str, expires_at: int, gb: float) -> dict:
    body = {"name": name, "expires_at": expires_at,
            "days": max(1, math.ceil((expires_at - now()) / 86400)),  # на случай bad_days на старых панелях
            "traffic_limit_gb": gb, "device_limit": H1_DEVICE_LIMIT}
    if H1_INBOUNDS or H1_CHANNELS:
        body["manual"] = True
        if H1_INBOUNDS: body["inbound_ids"] = H1_INBOUNDS
        if H1_CHANNELS: body["channels"] = H1_CHANNELS
    try:
        return _cl(await _h1("POST", "/create", json=body))
    except H1Error as e:
        if e.status != 409: raise
        # клиент уже есть (повтор после таймаута / остаток от тестов) — приводим к нужным параметрам
        return await h1_patch(name, {"expires_at": expires_at, "traffic_limit_gb": gb,
                                     "device_limit": H1_DEVICE_LIMIT})

async def _sub_of(name: str, cl: dict) -> str:
    url = cl.get("sub_url") or cl.get("subscription_url")
    if not url:
        full = await h1_get(name)
        url = full.get("sub_url") or full.get("subscription_url")
    if not url: raise H1Error(502, "панель не вернула sub_url")
    return urljoin(H1_BASES[0] + "/", url)

async def usage(key_id) -> int:
    cl = await h1_get(key_id)
    return int(float(cl.get("traffic_used_gb") or 0) * GB)

_h1_miss_cache: dict[int, float] = {}   # tg_id -> ts последнего 404 в панели (чтобы не дёргать H1 на каждый клик)
_H1_MISS_TTL = 300

def _parse_ts(val) -> int:
    if val is None or val == "": return 0
    if isinstance(val, (int, float)):
        v = int(val)
        return v // 1000 if v > 10**12 else v
    s = str(val).strip()
    if s.isdigit():
        v = int(s)
        return v // 1000 if v > 10**12 else v
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0

def _extract_clients(resp) -> list[dict]:
    if isinstance(resp, list): return [x for x in resp if isinstance(x, dict)]
    if isinstance(resp, dict):
        for k in ("clients", "items", "data", "results"):
            if isinstance(resp.get(k), list):
                return [x for x in resp[k] if isinstance(x, dict)]
    return []

def _upsert_from_h1_client(tg_id: int, cl: dict) -> str:
    """Создаёт или восстанавливает пользователя в локальной БД по данным клиента из H1Cloud.
    Не затирает уже активных/забаненных пользователей и сохраняет привязанные устройства + лимит устройств."""
    name = cl.get("name") or f"tg{tg_id}"
    exp = _parse_ts(cl.get("expires_at") or cl.get("expire_at") or cl.get("expiry_time"))
    raw_gb = cl.get("traffic_limit_gb")
    gb = float(raw_gb) if raw_gb not in (None, "") else 0.0
    t = now()
    disabled = cl.get("enabled") is False or cl.get("active") is False or cl.get("status") in ("disabled", "expired", "banned")
    status = "active" if (exp > t and not disabled) else "expired"
    has_paid_pay = bool(db.execute(
        "SELECT 1 FROM payments WHERE tg_id=? AND status='paid' AND plan_key NOT IN ('test1','x') LIMIT 1", (tg_id,)
    ).fetchone())
    # gb == 0 в H1Cloud означает безлимит; триалом считаем только без оплат и с остатком <= TRIAL_HOURS + 1 ч
    is_trial_client = (not has_paid_pay) and (gb > 0) and (gb <= TRIAL_GB + 0.1) and ((exp - t) <= TRIAL_HOURS * 3600 + 3600)
    plan = "trial" if is_trial_client else "paid"
    limit_bytes = int(gb * GB) if gb > 0 else int(PAID_GB * GB)
    raw_url = cl.get("sub_url") or cl.get("subscription_url") or ""
    url = urljoin(H1_BASES[0] + "/", raw_url) if raw_url else ""

    u = get_user(tg_id)
    if not u:
        restored_devs = [
            r[0] for r in db.execute(
                "SELECT hwid FROM device_info WHERE tg_id=? ORDER BY last_seen DESC", (tg_id,)
            ).fetchall()
        ]
        if not restored_devs:
            restored_devs = [
                r[0] for r in db.execute(
                    "SELECT hwid FROM hwids WHERE tg_id=? ORDER BY used_at DESC", (tg_id,)
                ).fetchall()
            ]
        paid_rows = db.execute(
            "SELECT devices FROM payments WHERE tg_id=? AND status='paid' AND plan_key NOT IN ('test1','x')", (tg_id,)
        ).fetchall()
        active_extra = db.execute(
            "SELECT COUNT(*) FROM extra_slots WHERE tg_id=? AND expires_at>?", (tg_id, t)
        ).fetchone()[0]
        max_paid_devs = max([r[0] for r in paid_rows if r[0] and r[0] > 0] or [0])
        base_lim = max(DEFAULT_DEVICES, max_paid_devs, len(restored_devs) - active_extra)
        restored_limit = base_lim + active_extra
        db.execute(
            "INSERT INTO users(tg_id,token,key_id,access_url,plan,limit_bytes,expires_at,status,created_at,device_limit,base_device_limit,devices,trial_used) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1)",
            (tg_id, secrets.token_urlsafe(16), name, url, plan, limit_bytes, exp, status, t,
             restored_limit, base_lim, json.dumps(restored_devs[:restored_limit])))
        return "created"
    if u["status"] == "banned":
        return "skipped"
    if u["status"] == "new" or not u["key_id"] or (status == "active" and exp > (u["expires_at"] or 0)):
        cur_devs = devices_of(u)
        if not cur_devs:
            cur_devs = [
                r[0] for r in db.execute(
                    "SELECT hwid FROM device_info WHERE tg_id=? ORDER BY last_seen DESC", (tg_id,)
                ).fetchall()
            ]
        active_extra = db.execute(
            "SELECT COUNT(*) FROM extra_slots WHERE tg_id=? AND expires_at>?", (tg_id, t)
        ).fetchone()[0]
        base_lim = max(u["base_device_limit"] or u["device_limit"] or DEFAULT_DEVICES, len(cur_devs) - active_extra)
        cur_limit = base_lim + active_extra
        db.execute(
            "UPDATE users SET key_id=?, access_url=COALESCE(NULLIF(?,''),access_url), plan=?, "
            "limit_bytes=?, expires_at=?, status=?, base_device_limit=?, device_limit=?, devices=?, trial_used=1 WHERE tg_id=?",
            (name, url, plan, limit_bytes, exp, status, base_lim, cur_limit, json.dumps(cur_devs[:cur_limit]), tg_id))
        return "updated"
    return "skipped"

async def sync_from_h1() -> dict:
    """Подтягивает всех клиентов вида tg<id> из панели H1Cloud в локальную БД.
    Все сетевые запросы выполняются вне _lock, чтобы не замораживать бота и /sub при тормозах панели."""
    res = {"created": 0, "updated": 0, "skipped": 0, "total": 0}
    try:
        raw = await _h1("GET", "/clients")
    except H1Error as e:
        logging.warning("sync_from_h1: панель ответила %s", e)
        return res
    clients = _extract_clients(raw)
    res["total"] = len(clients)
    fetched: list[tuple[int, dict]] = []
    for cl in clients:
        name = str(cl.get("name") or "")
        m = re.fullmatch(r"tg(\d+)", name)
        if not m: continue
        tg_id = int(m.group(1))
        if not (cl.get("sub_url") or cl.get("subscription_url")):
            try: cl = await h1_get(name)
            except Exception: pass
        fetched.append((tg_id, cl))
    async with _lock:
        for tg_id, cl in fetched:
            act = _upsert_from_h1_client(tg_id, cl)
            res[act] += 1
            _h1_miss_cache.pop(tg_id, None)
        db.commit()
    return res

async def _sync_user_from_h1_nolock(tg_id: int, force: bool = False):
    """Проверяет, есть ли клиент tg<tg_id> уже в H1Cloud. Вызывать под _lock.
    Если есть — восстанавливает реальную подписку в БД и блокирует повторный триал."""
    u = get_user(tg_id)
    if not u or u["status"] != "new":
        return u
    t = time.time()
    if not force and t - _h1_miss_cache.get(tg_id, 0) < _H1_MISS_TTL:
        return u
    name = f"tg{tg_id}"
    try:
        cl = await h1_get(name)
    except H1Error as e:
        if e.status == 404:
            _h1_miss_cache[tg_id] = t
            return u
        raise
    _upsert_from_h1_client(tg_id, cl)
    db.commit()
    _h1_miss_cache.pop(tg_id, None)
    return get_user(tg_id)

async def sync_user_from_h1(tg_id: int, force: bool = False):
    async with _ulock(tg_id):
        return await _sync_user_from_h1_nolock(tg_id, force=force)

_FWD_REQ = ("x-hwid", "user-agent", "x-device-os", "x-ver-os", "x-device-model", "accept-language")
_FWD_RESP = {"subscription-userinfo", "profile-title", "profile-update-interval", "profile-web-page-url",
             "support-url", "announce", "announce-url", "routing", "content-disposition", "content-type"}

async def fetch_sub(u, req_headers) -> tuple[bytes, dict]:
    """Забирает подписку с панели (sub_url не светим пользователю) и возвращает тело + заголовки."""
    url = (u["access_url"] or "").strip()
    if not url:
        raise H1Error(404, "пустой access_url")
    fwd = {k.lower(): v for k, v in req_headers.items() if k.lower() in _FWD_REQ}
    r = await _http.get(url, headers=fwd, timeout=T_READ)
    if r.status_code != 200:
        detail = (r.text or "").strip()[:120]
        raise H1Error(r.status_code, detail or "подписка панели недоступна")
    return r.content, {k.lower(): v for k, v in r.headers.items() if k.lower() in _FWD_RESP}

# ---------- логика ----------
_lock = asyncio.Lock()
_user_locks: dict[int, asyncio.Lock] = {}

def _ulock(tg_id: int) -> asyncio.Lock:
    """Персональный lock на пользователя — операции разных юзеров не блокируют друг друга."""
    lk = _user_locks.get(tg_id)
    if lk is None:
        if len(_user_locks) > 4000:
            for k in [k for k, v in _user_locks.items() if not v.locked()]:
                _user_locks.pop(k, None)
        lk = asyncio.Lock()
        _user_locks[tg_id] = lk
    return lk

def _sync_device_limit_nolock(tg_id: int, commit: bool = False) -> int:
    """Пересчитывает users.device_limit = base_device_limit + активные extra_slots; при снижении режет хвост devices."""
    t = now()
    db.execute("DELETE FROM extra_slots WHERE tg_id=? AND expires_at<=?", (tg_id, t))
    u = get_user(tg_id)
    if not u:
        return DEFAULT_DEVICES
    extra_cnt = db.execute("SELECT COUNT(*) FROM extra_slots WHERE tg_id=? AND expires_at>?", (tg_id, t)).fetchone()[0]
    base_lim = max(1, u["base_device_limit"] if u["base_device_limit"] is not None else (u["device_limit"] or DEFAULT_DEVICES))
    total_lim = base_lim + extra_cnt
    devs = devices_of(u)
    if len(devs) > total_lim:
        db.execute("UPDATE users SET base_device_limit=?, device_limit=?, devices=? WHERE tg_id=?",
                   (base_lim, total_lim, json.dumps(devs[:total_lim]), tg_id))
    else:
        db.execute("UPDATE users SET base_device_limit=?, device_limit=? WHERE tg_id=?",
                   (base_lim, total_lim, tg_id))
    if commit:
        db.commit()
    return total_lim

def expire_extra_slots() -> int:
    """Удаляет истёкшие доп. слоты устройств и актуализирует device_limit у затронутых пользователей."""
    t = now()
    tgs = [r[0] for r in db.execute("SELECT DISTINCT tg_id FROM extra_slots WHERE expires_at<=?", (t,)).fetchall()]
    if not tgs:
        return 0
    for tg_id in tgs:
        _sync_device_limit_nolock(tg_id, commit=False)
    db.commit()
    return len(tgs)

async def _start_trial_nolock(u):
    """Создаёт в панели trial-клиента (TRIAL_HOURS ч, TRIAL_GB ГБ) тем же путём, что и платный доступ
    (h1_create + sub_url), и помечает trial_used=1. Вызывать под _lock. Истекает как обычная подписка (expire_due)."""
    name, exp = f"tg{u['tg_id']}", now() + TRIAL_HOURS * 3600
    cl = await h1_create(name, exp, TRIAL_GB)
    url = await _sub_of(name, cl)
    db.execute("UPDATE users SET key_id=?,access_url=?,plan='trial',limit_bytes=?,expires_at=?,status='active',"
               "trial_used=1,notified_exp=0,notified_traffic=0 WHERE tg_id=?",
               (name, url, TRIAL_BYTES, exp, u["tg_id"]))
    db.commit()
    _h1_miss_cache.pop(u["tg_id"], None)

async def start_trial(tg_id: int, username: str | None = None):
    """Выдача пробного периода по кнопке. Возвращает (статус, user): ok | used | active | banned.
    Повторная проверка на бэкенде под _ulock + атомарный UPDATE trial_used=1 ДО обращения к панели
    (двойной клик / параллельные запросы не выдадут второй триал). При сбое панели флаг откатывается
    и исключение уходит наверх (пользователь может попробовать снова)."""
    async with _ulock(tg_id):
        u = ensure_user(tg_id, username)
        if u["status"] == "new":     # анти-абуз после пересборки БД: клиент мог уже существовать в панели
            u = await _sync_user_from_h1_nolock(tg_id, force=True)
        if u["status"] == "banned": return "banned", u
        if u["status"] == "active": return "active", u
        if not trial_available(u): return "used", u
        if not db.execute("UPDATE users SET trial_used=1 WHERE tg_id=? AND trial_used=0 AND status='new'",
                          (tg_id,)).rowcount:
            return "used", u
        db.commit()
        try:
            await _start_trial_nolock(u)
        except Exception:
            db.execute("UPDATE users SET trial_used=0 WHERE tg_id=? AND status='new'", (tg_id,))
            db.commit()
            raise
        return "ok", get_user(tg_id)

async def resolve_sub(token: str, hwid: str, model: str = "", os_name: str = ""):
    """Вызывается при каждом запросе подписки из Happ. Возвращает (статус, user).
    model / os_name — заголовки x-device-model / x-device-os: сохраняются для админки."""
    row = db.execute("SELECT tg_id FROM users WHERE token=?", (token,)).fetchone()
    if not row:
        return "not_found", None
    tg_id = row["tg_id"]
    async with _ulock(tg_id):
        u = get_user(tg_id)
        if not u: return "not_found", None
        if u["status"] in ("banned", "expired"): return u["status"], u
        t = now()
        if u["status"] == "active" and (u["expires_at"] or 0) <= t:
            return "expired", u

        if u["status"] == "new":  # первое подключение = сначала сверяем с H1Cloud (анти-абуз после пересборки)
            try:
                u = await _sync_user_from_h1_nolock(tg_id, force=True)
            except Exception:
                logging.exception("sync_user_from_h1 failed for %s", tg_id)
            if u["status"] in ("banned", "expired"):
                return u["status"], u
            if u["status"] == "active" and (u["expires_at"] or 0) <= now():
                return "expired", u

        if u["status"] == "new":  # точно новый клиент — проверяем, не потрачен ли триал
            if u["trial_used"]:
                return "expired", u
            owner = db.execute("SELECT tg_id FROM hwids WHERE hwid=?", (hwid,)).fetchone()
            if owner and owner["tg_id"] != tg_id: return "hwid_used", u   # анти-абуз триала
            await _start_trial_nolock(u)
            u = get_user(tg_id)

        # Синхронизируем актуальный лимит устройств (с учётом истёкших доп. слотов) и читаем devs ПОСЛЕ синка
        limit = _sync_device_limit_nolock(tg_id, commit=False)
        u = get_user(tg_id)
        devs = devices_of(u)

        if hwid not in devs:
            if u["plan"] == "trial":                       # анти-абуз: устройство уже привязано к другому аккаунту
                owner = db.execute("SELECT tg_id FROM hwids WHERE hwid=?", (hwid,)).fetchone()
                if owner and owner["tg_id"] != tg_id:
                    db.commit()
                    return "hwid_used", u
            if len(devs) >= max(1, limit):
                db.commit()
                return "device_limit", u
            devs.append(hwid)
            db.execute("UPDATE users SET devices=? WHERE tg_id=?", (json.dumps(devs), tg_id))
            db.execute("INSERT OR IGNORE INTO hwids VALUES(?,?,?)", (hwid, tg_id, now()))
        _touch_device(hwid, tg_id, model, os_name)
        db.commit()
        return "ok", get_user(tg_id)

def _touch_device(hwid: str, tg_id: int, model: str, os_name: str):
    """Запоминает модель/ОС устройства (пустые значения не затирают уже известные)."""
    t, model, os_name = now(), (model or "").strip()[:60], (os_name or "").strip()[:30]
    db.execute("INSERT INTO device_info(hwid,tg_id,model,os,first_seen,last_seen) VALUES(?,?,?,?,?,?) "
               "ON CONFLICT(hwid) DO UPDATE SET tg_id=excluded.tg_id, last_seen=excluded.last_seen, "
               "model=COALESCE(NULLIF(excluded.model,''),model), os=COALESCE(NULLIF(excluded.os,''),os)",
               (hwid, tg_id, model, os_name, t, t))

def _hh(hwid: str) -> str:
    """Короткий отпечаток hwid для callback_data (лимит 64 байта)."""
    return hashlib.sha1(hwid.encode()).hexdigest()[:8]

def device_list(u) -> list[dict]:
    """Привязанные устройства пользователя: [{hwid, h, model, os}], в порядке привязки."""
    out = []
    for hw in devices_of(u):
        r = db.execute("SELECT model,os FROM device_info WHERE hwid=?", (hw,)).fetchone()
        out.append({"hwid": hw, "h": _hh(hw), "model": (r["model"] if r else "") or "", "os": (r["os"] if r else "") or ""})
    return out

def unbind_device(tg_id: int, h: str) -> dict | None:
    """Отвязывает одно устройство по отпечатку h. Лимит устройств (оплаченные слоты) не меняется.
    Возвращает {hwid, model, os} отвязанного устройства или None, если его уже нет."""
    u = get_user(tg_id)
    if not u: return None
    devs = device_list(u)
    d = next((x for x in devs if x["h"] == h), None)
    if not d: return None
    left = [x["hwid"] for x in devs if x["h"] != h]
    db.execute("UPDATE users SET devices=? WHERE tg_id=?", (json.dumps(left), tg_id))
    db.commit()
    return d

async def _recreate(u, exp: int, gb: float | None = None):
    """Клиента нет в панели (удалили руками / user_not_found) — создаём заново до срока exp и обновляем sub_url в БД.
    Лимит трафика — прежний (или gb, если задан). Вызывать под _lock. Счётчик трафика у нового клиента с нуля."""
    name = u["key_id"] or f"tg{u['tg_id']}"
    cl = await h1_create(name, exp, u["limit_bytes"] / GB if gb is None else gb)
    url = await _sub_of(name, cl)
    db.execute("UPDATE users SET key_id=?,access_url=?,notified_traffic=0 WHERE tg_id=?", (name, url, u["tg_id"]))
    db.commit()
    logging.warning("клиент %s отсутствовал в панели — пересоздан (до %s)", name, exp)

async def restore_client(tg_id: int, stale_url: str | None = None):
    """Автовосстановление активного пользователя на оставшийся срок. Возвращает свежую строку user
    или None, если пользователь не активен / срок уже вышел. stale_url защищает от двойного пересоздания
    при параллельных запросах: если sub_url в БД уже обновили — просто возвращаем его."""
    async with _ulock(tg_id):
        u = get_user(tg_id)
        if not u or u["status"] != "active" or u["expires_at"] <= now(): return None
        if stale_url is not None and u["access_url"] != stale_url: return u
        await _recreate(u, u["expires_at"])
        return get_user(tg_id)

async def fetch_sub_restoring(u, req_headers):
    """Забирает подписку; если панель отвечает 404 (активный в БД клиент пропал из панели) — пересоздаёт клиента
    и пробует ещё раз. Возвращает (body, headers, user) или None, если восстановить нельзя (срок вышел)."""
    try:
        body, hdrs = await fetch_sub(u, req_headers)
        return body, hdrs, u
    except H1Error as e:
        if e.status != 404: raise
    u = await restore_client(u["tg_id"], u["access_url"])
    if not u: return None
    body, hdrs = await fetch_sub(u, req_headers)
    return body, hdrs, u

async def expire_due() -> list[int]:
    """Истечение подписок и временных доп. слотов. Сетевые DELETE в H1 выполняются вне глобального лока."""
    expire_extra_slots()
    due_rows = db.execute("SELECT tg_id, key_id FROM users WHERE status='active' AND expires_at<=?", (now(),)).fetchall()
    done = []
    for row in due_rows:
        tg_id = row["tg_id"]
        async with _ulock(tg_id):
            u = get_user(tg_id)
            if not u or u["status"] != "active" or (u["expires_at"] or 0) > now():
                continue
            if u["key_id"]:
                try: await h1_delete(u["key_id"])
                except Exception: logging.exception("не удалось удалить клиента %s в панели при истечении (срок в панели истечёт сам)", u["key_id"])
            db.execute("UPDATE users SET status='expired' WHERE tg_id=?", (tg_id,))
            db.commit()
            done.append(tg_id)
    return done

# --- внутренние операции (вызывать под _ulock(tg_id)) ---
async def _grant_nolock(u, days: float, gb: float, device_limit: int | None = None):
    """Выдаёт доступ «с нуля»: старый клиент удаляется, создаётся новый. device_limit=None — базовый лимит не трогаем;
    иначе обновляем base_device_limit (активные оплаченные extra_slots сохраняются!).
    Список устройств перечитывается ПОСЛЕ await, чтобы не затереть отвязки."""
    tg_id = u["tg_id"]
    name, exp = f"tg{tg_id}", now() + int(days * 86400)
    if u["key_id"]: await h1_delete(u["key_id"])
    cl = await h1_create(name, exp, gb)
    url = await _sub_of(name, cl)
    db.execute("UPDATE users SET key_id=?,access_url=?,plan='paid',limit_bytes=?,expires_at=?,"
               "status='active',trial_used=1,notified_exp=0,notified_traffic=0 WHERE tg_id=?",
               (name, url, int(gb * GB), exp, tg_id))
    if device_limit is not None:
        db.execute("UPDATE users SET base_device_limit=? WHERE tg_id=?", (max(1, int(device_limit)), tg_id))
    _sync_device_limit_nolock(tg_id, commit=True)

async def _extend_nolock(u, hours: float, gb: float | None = None):
    """Продлевает активного пользователя. gb — если задан, заодно меняет лимит трафика (триал → платный)."""
    exp = u["expires_at"] + int(hours * 3600)
    body = {"expires_at": exp}                    # абсолютная дата — повтор безопасен
    if gb is not None: body["traffic_limit_gb"] = gb
    try:
        await h1_patch(u["key_id"], body)
    except H1Error as e:
        if e.status != 404: raise
        await _recreate(u, exp, gb)               # клиента удалили в панели — создаём заново сразу на новый срок
    db.execute("UPDATE users SET expires_at=?,notified_exp=0,notified_traffic=0 WHERE tg_id=?", (exp, u["tg_id"]))
    if gb is not None:
        db.execute("UPDATE users SET limit_bytes=? WHERE tg_id=?", (int(gb * GB), u["tg_id"]))
    db.commit()

async def grant(tg_id: int, days: float, gb: float, devices: int | None = None):
    async with _ulock(tg_id):
        await _grant_nolock(ensure_user(tg_id), days, gb, devices)

async def extend(tg_id: int, hours: float) -> bool:
    async with _ulock(tg_id):
        u = get_user(tg_id)
        if not u or u["status"] != "active" or (u["expires_at"] or 0) <= now(): return False
        await _extend_nolock(u, hours)
        return True

async def ban(tg_id: int):
    async with _ulock(tg_id):
        u = get_user(tg_id)
        if u and u["key_id"]: await h1_delete(u["key_id"])
        db.execute("UPDATE users SET status='banned' WHERE tg_id=?", (tg_id,)); db.commit()

def add_device_slot(tg_id: int, days: int | None = None):
    """Добавляет слот устройства: с days — временный оплаченный слот (extra_slots), без days — постоянный +1 (админка)."""
    t = now()
    if days and days > 0:
        db.execute("INSERT INTO extra_slots(tg_id,expires_at,created_at) VALUES(?,?,?)",
                   (tg_id, t + int(days * 86400), t))
    else:
        db.execute("UPDATE users SET base_device_limit=COALESCE(base_device_limit,device_limit,1)+1 WHERE tg_id=?", (tg_id,))
    _sync_device_limit_nolock(tg_id, commit=True)

def remove_device_slot(tg_id: int) -> tuple[int, int] | None:
    """−1 слот (не ниже 1). Сначала убирает ближайший временный extra_slot, если нет — уменьшает base_device_limit.
    Возвращает (новый_лимит, сколько_устройств_отвязано) или None, если пользователя нет."""
    u = get_user(tg_id)
    if not u: return None
    before_devs = len(devices_of(u))
    t = now()
    slot = db.execute("SELECT id FROM extra_slots WHERE tg_id=? AND expires_at>? ORDER BY expires_at ASC LIMIT 1", (tg_id, t)).fetchone()
    if slot:
        db.execute("DELETE FROM extra_slots WHERE id=?", (slot["id"],))
    else:
        base_lim = max(1, (u["base_device_limit"] if u["base_device_limit"] is not None else (u["device_limit"] or 1)) - 1)
        db.execute("UPDATE users SET base_device_limit=? WHERE tg_id=?", (base_lim, tg_id))
    limit = _sync_device_limit_nolock(tg_id, commit=True)
    return limit, max(0, before_devs - limit)

def reset_devices(tg_id: int):
    """Очищает список привязанных устройств (глобальная защита триала по hwids остаётся)."""
    db.execute("UPDATE users SET devices='[]' WHERE tg_id=?", (tg_id,)); db.commit()

# ---------- админ: поиск, время, отзыв доступа ----------
def find_user(q: str):
    """Поиск по числовому TG ID или @username (без учёта регистра)."""
    q = (q or "").strip().lstrip("@")
    if not q: return None
    if q.isdigit(): return get_user(int(q))
    return db.execute("SELECT * FROM users WHERE LOWER(username)=LOWER(?)", (q,)).fetchone()

async def shift_time(tg_id: int, hours: float) -> str:
    """+/− часы к сроку. Возвращает ok | expired (срок ушёл в прошлое: клиент удалён, статус expired) | noop.
    Плюс для неактивного/истёкшего пользователя выдаёт доступ заново; минус для неактивного ничего не делает."""
    async with _ulock(tg_id):
        u = get_user(tg_id)
        if not u or u["status"] == "banned": return "noop"
        t = now()
        active = u["status"] == "active" and (u["expires_at"] or 0) > t
        if hours > 0:
            if active:
                await _extend_nolock(u, hours)
            else:
                gb = (u["limit_bytes"] / GB) if (u["limit_bytes"] or 0) > 0 else PAID_GB
                await _grant_nolock(u, hours / 24, gb)
            return "ok"
        if not active: return "noop"
        exp = u["expires_at"] + int(hours * 3600)
        if exp <= t:
            if u["key_id"]: await h1_delete(u["key_id"])
            db.execute("UPDATE users SET status='expired',expires_at=? WHERE tg_id=?", (exp, tg_id)); db.commit()
            return "expired"
        await _extend_nolock(u, hours)
        return "ok"

async def revoke(tg_id: int) -> bool:
    """Полный отзыв доступа без бана: клиент удаляется из панели, expired, срок 0, устройства очищены."""
    async with _ulock(tg_id):
        u = get_user(tg_id)
        if not u or u["status"] == "banned": return False
        if u["key_id"]: await h1_delete(u["key_id"])
        db.execute("UPDATE users SET status='expired',expires_at=0,devices='[]' WHERE tg_id=?", (tg_id,)); db.commit()
        return True

# ---------- промокоды (одноразовые) ----------
_PROMO_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # без похожих 0/O, 1/I/L
_CYR2LAT = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")  # кириллица, случайно набранная вместо латиницы
_promo_fails: dict[int, list[int]] = {}
PROMO_MAX_FAILS, PROMO_WINDOW = 5, 600                  # 5 неверных кодов за 10 минут -> пауза
_promo_gc_at = 0.0

def _promo_gc(t: int):
    """Раз в минуту выкидывает из _promo_fails тех, у кого все неудачи старше окна (иначе словарь растёт вечно)."""
    global _promo_gc_at
    if t - _promo_gc_at < 60: return
    _promo_gc_at = t
    for k in [k for k, v in _promo_fails.items() if not any(x > t - PROMO_WINDOW for x in v)]:
        del _promo_fails[k]

def norm_code(raw: str) -> str:
    """'hutz-ab12-cd34', 'HUTZ AB12 CD34', 'hutzab12cd34' -> 'HUTZ-AB12-CD34'."""
    s = re.sub(r"[^A-Z0-9]", "", (raw or "").upper().translate(_CYR2LAT))
    return f"HUTZ-{s[4:8]}-{s[8:]}" if s.startswith("HUTZ") and len(s) == 12 else s

def _new_code() -> str:
    g = lambda: "".join(secrets.choice(_PROMO_ALPHABET) for _ in range(4))
    return f"HUTZ-{g()}-{g()}"

def apply_discount(price: int, discount_pct: int) -> int:
    """Возвращает цену со скидкой (не ниже 1 ₽)."""
    pct = max(0, min(99, int(discount_pct or 0)))
    return max(1, round(price * (100 - pct) / 100)) if pct else price

def create_custom_promos(kind: str = "days", days: int = 0, devices: int = 1, discount_pct: int = 0,
                         max_uses: int = 1, count: int = 1, custom_code: str | None = None) -> list[str]:
    """Создаёт 1 кастомный промокод (если задан custom_code) или count случайных кодов.
    kind: 'days' (подписка на days дней и devices устройств) | 'discount' (скидка discount_pct% на оплату)."""
    kind = "discount" if kind == "discount" else "days"
    days = max(0, int(days))
    devices = max(1, int(devices))
    discount_pct = max(0, min(95, int(discount_pct)))
    if kind == "discount" and discount_pct < 1:
        raise ValueError("Скидка должна быть от 1 до 95%.")
    if kind == "days" and days < 1:
        raise ValueError("Укажите минимум 1 день подписки.")
    max_uses = max(1, int(max_uses))
    count = max(1, min(100, int(count)))
    t = now()

    if custom_code:
        code = norm_code(custom_code)
        if len(code) < 3 or len(code) > 32:
            raise ValueError("Код должен содержать от 3 до 32 латинских букв/цифр.")
        try:
            db.execute(
                "INSERT INTO promo_codes(code,days,devices,is_used,created_at,kind,discount_pct,max_uses,uses_count) "
                "VALUES(?,?,?,0,?,?,?,?,0)",
                (code, days, devices, t, kind, discount_pct, max_uses))
        except sqlite3.IntegrityError:
            raise ValueError(f"Промокод {code} уже существует.")
        db.commit()
        return [code]

    codes = []
    while len(codes) < count:
        code = _new_code()
        try:
            db.execute(
                "INSERT INTO promo_codes(code,days,devices,is_used,created_at,kind,discount_pct,max_uses,uses_count) "
                "VALUES(?,?,?,0,?,?,?,?,0)",
                (code, days, devices, t, kind, discount_pct, max_uses))
        except sqlite3.IntegrityError:
            continue
        codes.append(code)
    db.commit()
    return codes

def gen_promos(days: int, devices: int, n: int) -> list[str]:
    """Создаёт n уникальных одноразовых кодов на days дней и devices устройств."""
    return create_custom_promos(kind="days", days=days, devices=devices, max_uses=1, count=n)

def promos_left() -> int:
    return db.execute("SELECT COUNT(*) FROM promo_codes WHERE is_used=0 AND uses_count < max_uses").fetchone()[0]

def list_active_promos(limit: int = 20):
    return db.execute(
        "SELECT * FROM promo_codes WHERE is_used=0 AND uses_count < max_uses "
        "ORDER BY (max_uses > 1) DESC, created_at DESC LIMIT ?", (limit,)).fetchall()

def delete_promo(code: str) -> bool:
    cur = db.execute("DELETE FROM promo_codes WHERE code=?", (code,))
    db.execute("DELETE FROM promo_uses WHERE code=?", (code,))
    db.commit()
    return bool(cur.rowcount)

async def redeem_promo(tg_id: int, raw: str):
    """Активация кода. Возвращает (статус, user, promo):
    ok | ok_discount | discount_better | invalid | used | used_self | banned | throttled.
    Глобальный _lock держится только на время атомарного резервирования кода (без сетевых вызовов)."""
    code, t = norm_code(raw), now()
    async with _ulock(tg_id):
        async with _lock:
            _promo_gc(t)
            fails = [x for x in _promo_fails.get(tg_id, []) if x > t - PROMO_WINDOW]
            if len(fails) >= PROMO_MAX_FAILS: return "throttled", None, None
            p = db.execute("SELECT * FROM promo_codes WHERE code=?", (code,)).fetchone()
            if not p:
                _promo_fails[tg_id] = fails + [t]
                return "invalid", None, None
            already = db.execute("SELECT 1 FROM promo_uses WHERE code=? AND tg_id=?", (code, tg_id)).fetchone()
            if already or (p["max_uses"] <= 1 and p["used_by"] == tg_id):
                return "used_self", None, p
            if p["is_used"] or (p["uses_count"] or 0) >= (p["max_uses"] or 1):
                _promo_fails[tg_id] = fails + [t]
                return "used", None, None
            u = ensure_user(tg_id)
            if u["status"] == "banned": return "banned", u, p
            kind = p["kind"] or "days"
            if kind == "discount" and (u["discount_pct"] or 0) >= (p["discount_pct"] or 0):
                return "discount_better", u, p
            # «занимаем» активацию до обращения к панели
            cur = db.execute(
                "UPDATE promo_codes SET uses_count=uses_count+1, "
                "is_used=CASE WHEN uses_count+1 >= max_uses THEN 1 ELSE 0 END, "
                "used_by=?, used_at=? WHERE code=? AND is_used=0 AND uses_count < max_uses",
                (tg_id, t, code))
            if not cur.rowcount:
                return "used", None, None
            db.execute("INSERT OR IGNORE INTO promo_uses(code,tg_id,used_at) VALUES(?,?,?)", (code, tg_id, t))
            if kind == "discount":
                db.execute("UPDATE users SET discount_pct=?, discount_code=? WHERE tg_id=?",
                           (p["discount_pct"], code, tg_id))
                db.commit()
                _promo_fails.pop(tg_id, None)
                return "ok_discount", get_user(tg_id), p
            db.commit()

        # Сетевые операции с H1Cloud выполняются только под _ulock(tg_id)
        try:
            u = get_user(tg_id)
            if u["status"] == "active" and (u["expires_at"] or 0) > now():
                await _extend_nolock(u, p["days"] * 24, PAID_GB if u["plan"] != "paid" else None)
                u_fresh = get_user(tg_id)
                cur_base = u_fresh["base_device_limit"] if u_fresh["base_device_limit"] is not None else (u_fresh["device_limit"] or 1)
                db.execute("UPDATE users SET plan='paid', base_device_limit=? WHERE tg_id=?",
                           (max(cur_base, p["devices"]), tg_id))
                _sync_device_limit_nolock(tg_id, commit=True)
            else:
                await _grant_nolock(u, p["days"], PAID_GB, p["devices"])
        except Exception:
            async with _lock:
                db.execute(
                    "UPDATE promo_codes SET uses_count=MAX(0,uses_count-1), is_used=0, "
                    "used_by=CASE WHEN uses_count<=1 THEN NULL ELSE used_by END, "
                    "used_at=CASE WHEN uses_count<=1 THEN NULL ELSE used_at END WHERE code=?", (code,))
                db.execute("DELETE FROM promo_uses WHERE code=? AND tg_id=?", (code, tg_id))
                db.commit()
            raise
        _promo_fails.pop(tg_id, None)
        return "ok", get_user(tg_id), p

# ---------- платежи (RollyPay) ----------
def create_payment_row(order_id: str, tg_id: int, key: str, days: int, devices: int, amount: int, method: str):
    db.execute("INSERT INTO payments(order_id,tg_id,plan_key,days,devices,amount,method,status,created_at) "
               "VALUES(?,?,?,?,?,?,?,'pending',?)", (order_id, tg_id, key, days, devices, amount, method, now()))
    db.commit()

def get_payment_row(order_id: str): return db.execute("SELECT * FROM payments WHERE order_id=?", (order_id,)).fetchone()

def set_payment_link(order_id: str, rp_id: str, url: str):
    db.execute("UPDATE payments SET rp_payment_id=?, pay_url=? WHERE order_id=?", (rp_id, url, order_id)); db.commit()

def mark_payment_failed(order_id: str):
    db.execute("UPDATE payments SET status='failed' WHERE order_id=? AND status='pending'", (order_id,)); db.commit()

async def fulfill_payment(order_id: str):
    """Идемпотентное зачисление. Возвращает ('ok', row) | ('already', row) | ('banned', row) | ('unknown', None).
    Заказ «занимается» атомарным UPDATE до обращения к панели; при сбое панели статус откатывается."""
    p0 = get_payment_row(order_id)
    if not p0: return "unknown", None
    async with _ulock(p0["tg_id"]):
        p = get_payment_row(order_id)
        if not p: return "unknown", None
        if p["status"] == "paid": return "already", p
        if not db.execute("UPDATE payments SET status='paid', paid_at=? WHERE order_id=? AND status!='paid'",
                          (now(), order_id)).rowcount:
            return "already", p
        db.commit()
        try:
            u, t = ensure_user(p["tg_id"]), now()
            if u["status"] == "banned" and p["plan_key"] != "test1":
                add_admin_log(f"⚠️ Оплата {p['amount']} ₽ от забаненного tg {p['tg_id']} (заказ {order_id}) — доступ НЕ выдан",
                              level="error", source="pay_banned")
                return "banned", get_payment_row(order_id)
            if p["plan_key"] == "test1":                   # тестовый платёж на 1 ₽ из админки — подписку не трогаем
                pass
            elif p["plan_key"] == "x":                     # доп. устройство: +1 временный слот на p['days'] (30 дн.)
                add_device_slot(p["tg_id"], days=p["days"] or EXTRA_DEVICE_DAYS)
            elif u["status"] == "active" and (u["expires_at"] or 0) > t:
                await _extend_nolock(u, p["days"] * 24, PAID_GB if u["plan"] != "paid" else None)
                u_fresh = get_user(p["tg_id"])
                cur_base = u_fresh["base_device_limit"] if u_fresh["base_device_limit"] is not None else (u_fresh["device_limit"] or 1)
                db.execute("UPDATE users SET plan='paid', base_device_limit=? WHERE tg_id=?",
                           (max(cur_base, p["devices"]), p["tg_id"]))
                _sync_device_limit_nolock(p["tg_id"], commit=True)
            else:
                await _grant_nolock(u, p["days"], PAID_GB, p["devices"])
            if p["plan_key"] != "test1" and (u["discount_pct"] or 0) > 0:
                db.execute("UPDATE users SET discount_pct=0, discount_code=NULL WHERE tg_id=?", (p["tg_id"],))
                db.commit()
        except Exception:
            db.execute("UPDATE payments SET status='pending', paid_at=NULL WHERE order_id=?", (order_id,))
            db.commit()
            raise
        return "ok", get_payment_row(order_id)

# ---------- уведомления (флаги в БД → нет спама после перезапуска) ----------
def notify_expiring() -> list[tuple[int, int]]:
    """[(tg_id, осталось_секунд)]: платным — за NOTIFY_EXPIRY_HOURS (24 ч), тесту — за NOTIFY_TRIAL_HOURS."""
    t = now()
    rows = db.execute(
        "SELECT tg_id,expires_at FROM users WHERE status='active' AND notified_exp=0 AND expires_at>? AND "
        "expires_at <= ? + CASE WHEN plan='trial' THEN ? ELSE ? END",
        (t, t, int(NOTIFY_TRIAL_HOURS * 3600), int(NOTIFY_EXPIRY_HOURS * 3600))).fetchall()
    if rows:
        db.executemany("UPDATE users SET notified_exp=1 WHERE tg_id=?", [(r["tg_id"],) for r in rows]); db.commit()
    return [(r["tg_id"], r["expires_at"] - t) for r in rows]

async def notify_traffic() -> list[tuple[int, int, int]]:
    """[(tg_id, used_bytes, limit_bytes)] для тех, кто впервые достиг порога трафика."""
    out = []
    unlim_bytes = 10000 * GB
    rows = db.execute("SELECT tg_id,key_id,limit_bytes FROM users "
                      "WHERE status='active' AND notified_traffic=0 AND limit_bytes>0 "
                      "AND limit_bytes<?", (unlim_bytes,)).fetchall()
    for r in rows:
        try: used = await usage(r["key_id"])
        except Exception: continue
        if used >= r["limit_bytes"] * NOTIFY_TRAFFIC_PCT / 100:
            cur = db.execute("UPDATE users SET notified_traffic=1 WHERE tg_id=? AND notified_traffic=0", (r["tg_id"],))
            db.commit()
            if cur.rowcount: out.append((r["tg_id"], used, r["limit_bytes"]))
    return out

# ---------- отзывы ----------
def has_user_review(tg_id: int) -> bool:
    return bool(db.execute("SELECT 1 FROM reviews WHERE tg_id=? LIMIT 1", (tg_id,)).fetchone())


def add_review(author: str, rating: int, tag: str, text: str, tg_id: int | None = None) -> int:
    cur = db.execute(
        "INSERT INTO reviews(tg_id, author, rating, tag, text, status, created_at) VALUES(?,?,?,?,?, 'pending', ?)",
        (tg_id, author, rating, tag, text, now()),
    )
    db.commit()
    return cur.lastrowid


def get_approved_reviews(limit: int = 20) -> list[dict]:
    rows = db.execute(
        "SELECT id, author, rating, tag, text, created_at FROM reviews "
        "WHERE status='approved' ORDER BY created_at DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def set_review_status(review_id: int, status: str) -> bool:
    if status not in ("pending", "approved", "rejected"):
        return False
    cur = db.execute("UPDATE reviews SET status=? WHERE id=?", (status, review_id))
    db.commit()
    return bool(cur.rowcount)
