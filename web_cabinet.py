"""Личный кабинет на сайте.

Вход без паролей: сайт выдаёт одноразовый токен -> пользователь открывает бота по ссылке
t.me/<bot>?start=login_<токен> и нажимает «Это я» -> сайт получает сессию (httpOnly-cookie).
Вся бизнес-логика (триал, промокоды, оплата, устройства) — те же функции core/rollypay, что и в боте.
"""
import asyncio, hashlib, logging, re, secrets, time, uuid
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
import core as c
import rollypay as rp

router = APIRouter(prefix="/api/cab")

COOKIE = "hutz_sid"
SESSION_TTL = 30 * 86400          # сессия живёт 30 дней
LOGIN_TTL = 600                   # на подтверждение входа в боте — 10 минут
SECURE_COOKIE = c.PUBLIC_URL.startswith("https://")

c.db.executescript("""
CREATE TABLE IF NOT EXISTS web_login(
  token TEXT PRIMARY KEY, tg_id INTEGER, device TEXT DEFAULT '', created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS web_sessions(
  sid_hash TEXT PRIMARY KEY, tg_id INTEGER NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL);
""")
c.db.commit()

# ---------- утилиты ----------
_hits: dict[str, list[float]] = {}

def _limited(key: str, limit: int, window: int) -> bool:
    """True, если лимит запросов за окно превышен (счётчик в памяти — для защиты от флуда достаточно)."""
    t = time.time()
    arr = [x for x in _hits.get(key, []) if x > t - window]
    if len(arr) >= limit:
        _hits[key] = arr
        return True
    arr.append(t)
    _hits[key] = arr
    if len(_hits) > 5000:
        for k in [k for k, v in _hits.items() if not v or v[-1] < t - 3600]:
            _hits.pop(k, None)
    return False

def _ip(request: Request) -> str:
    xf = request.headers.get("x-forwarded-for", "")
    return (xf.split(",")[0].strip() if xf else (request.client.host if request.client else "?")) or "?"

def _err(msg: str, code: int = 400, **extra) -> JSONResponse:
    return JSONResponse({"ok": False, "error": msg, **extra}, status_code=code,
                        headers={"Cache-Control": "no-store"})

def _ok(**data) -> JSONResponse:
    return JSONResponse({"ok": True, **data}, headers={"Cache-Control": "no-store"})

def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()

def _device_label(ua: str) -> str:
    ua = ua or ""
    os_ = ("Windows" if "Windows" in ua else "Android" if "Android" in ua else
           "iOS" if re.search(r"iPhone|iPad", ua) else "macOS" if "Mac OS" in ua else
           "Linux" if "Linux" in ua else "неизвестная ОС")
    br = ("Edge" if "Edg/" in ua else "Opera" if re.search(r"OPR/|Opera", ua) else
          "Yandex" if "YaBrowser" in ua else "Firefox" if "Firefox/" in ua else
          "Chrome" if "Chrome/" in ua else "Safari" if "Safari/" in ua else "браузер")
    return f"{br} · {os_}"

def _gc(t: int):
    c.db.execute("DELETE FROM web_login WHERE created_at<?", (t - LOGIN_TTL * 3,))
    c.db.execute("DELETE FROM web_sessions WHERE expires_at<?", (t,))

def _session_user(request: Request):
    sid = request.cookies.get(COOKIE, "")
    if not sid or len(sid) > 100:
        return None
    r = c.db.execute("SELECT tg_id FROM web_sessions WHERE sid_hash=? AND expires_at>?",
                     (_hash(sid), c.now())).fetchone()
    return c.get_user(r["tg_id"]) if r else None

def _csrf_ok(request: Request) -> bool:
    # кастомный заголовок нельзя отправить с чужого сайта без CORS-preflight
    return request.headers.get("x-requested-with") == "hutz"

async def _body(request: Request) -> dict:
    try:
        d = await request.json()
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

# ---------- функции для бота (подтверждение входа) ----------
def login_info(token: str):
    """Данные запроса входа или None, если токен неизвестен/протух/уже использован."""
    r = c.db.execute("SELECT * FROM web_login WHERE token=?", (token,)).fetchone()
    if not r or r["tg_id"] is not None or r["created_at"] < c.now() - LOGIN_TTL:
        return None
    return {"device": r["device"] or "неизвестное устройство"}

def confirm_login(token: str, tg_id: int) -> bool:
    cur = c.db.execute("UPDATE web_login SET tg_id=? WHERE token=? AND tg_id IS NULL AND created_at>=?",
                       (tg_id, token, c.now() - LOGIN_TTL))
    c.db.commit()
    return bool(cur.rowcount)

def cancel_login(token: str):
    c.db.execute("DELETE FROM web_login WHERE token=? AND tg_id IS NULL", (token,))
    c.db.commit()

# ---------- вход / выход ----------
@router.post("/login/start")
async def login_start(request: Request):
    if not _csrf_ok(request): return _err("bad_request", 403)
    if _limited("ls:" + _ip(request), 10, 600): return _err("Слишком много попыток, подождите несколько минут.", 429)
    from bot import _get_bot_username
    token = secrets.token_urlsafe(18)                      # A-Za-z0-9_- , 24 символа: подходит для start-параметра
    t = c.now()
    _gc(t)
    c.db.execute("INSERT INTO web_login(token,device,created_at) VALUES(?,?,?)",
                 (token, _device_label(request.headers.get("user-agent", "")), t))
    c.db.commit()
    try:
        uname = await _get_bot_username()
    except Exception:
        logging.exception("get_me failed")
        return _err("Не удалось связаться с Telegram, попробуйте позже.", 502)
    return _ok(token=token, url=f"https://t.me/{uname}?start=login_{token}", ttl=LOGIN_TTL)

@router.get("/login/poll")
async def login_poll(request: Request, token: str = ""):
    if len(token) > 64: return _err("bad_request", 400)
    if _limited("lp:" + _ip(request), 120, 600): return _err("Слишком часто.", 429)
    r = c.db.execute("SELECT * FROM web_login WHERE token=?", (token,)).fetchone()
    t = c.now()
    if not r or r["created_at"] < t - LOGIN_TTL:
        return _ok(status="expired")
    if r["tg_id"] is None:
        return _ok(status="pending")
    sid = secrets.token_urlsafe(32)
    c.db.execute("INSERT INTO web_sessions(sid_hash,tg_id,created_at,expires_at) VALUES(?,?,?,?)",
                 (_hash(sid), r["tg_id"], t, t + SESSION_TTL))
    c.db.execute("DELETE FROM web_login WHERE token=?", (token,))
    c.db.commit()
    resp = _ok(status="ok")
    resp.set_cookie(COOKIE, sid, max_age=SESSION_TTL, httponly=True, samesite="lax", secure=SECURE_COOKIE, path="/")
    return resp

@router.post("/logout")
async def logout(request: Request):
    if not _csrf_ok(request): return _err("bad_request", 403)
    sid = request.cookies.get(COOKIE, "")
    if sid:
        c.db.execute("DELETE FROM web_sessions WHERE sid_hash=?", (_hash(sid),))
        c.db.commit()
    resp = _ok()
    resp.delete_cookie(COOKIE, path="/")
    return resp

# ---------- данные кабинета ----------
def _plans_payload(disc: int) -> dict:
    packs = []
    for d, ms in c.PACKS.items():
        packs.append({"devices": d, "options": [
            {"key": f"d{d}m{m}", "months": m, "days": m * c.MONTH_DAYS, "price": p,
             "final": c.apply_discount(p, disc)} for m, p in ms.items()]})
    return {"packs": packs,
            "extra": {"key": "x", "days": c.EXTRA_DEVICE_DAYS, "price": c.EXTRA_DEVICE_RUB,
                      "final": c.apply_discount(c.EXTRA_DEVICE_RUB, disc)},
            "traffic": c.traffic_text(), "location": c.LOCATION}

@router.get("/me")
async def me(request: Request):
    u = _session_user(request)
    if not u: return _err("unauthorized", 401)
    tg_id = u["tg_id"]
    if u["status"] == "new":                               # как в боте: подтянуть уже существующий доступ из панели
        try: u = await asyncio.wait_for(c.sync_user_from_h1(tg_id), 6)
        except Exception: logging.warning("web sync_user_from_h1 %s: панель не ответила", tg_id)
    used = None
    if u["status"] == "active" and u["key_id"]:
        try: used = await asyncio.wait_for(c.usage(u["key_id"]), 5)     # панель медлит — показываем кабинет без трафика
        except Exception: used = None
    disc = u["discount_pct"] or 0
    pays = c.db.execute("SELECT order_id,plan_key,amount,method,status,created_at,paid_at FROM payments "
                        "WHERE tg_id=? ORDER BY created_at DESC LIMIT 10", (tg_id,)).fetchall()
    return _ok(
        user={"tg_id": tg_id, "username": u["username"] or "", "status": u["status"], "plan": u["plan"],
              "expires_at": u["expires_at"] or 0, "now": c.now(), "limit_bytes": u["limit_bytes"] or 0,
              "used_bytes": used, "device_limit": u["device_limit"] or 1, "discount_pct": disc,
              "trial_available": c.trial_available(u)},
        devices=[{"h": d["h"], "model": d["model"], "os": d["os"]} for d in c.device_list(u)],
        links=({"sub": c.sub_url(u), "open": f"{c.PUBLIC_URL}/open/{u['token']}"} if u["status"] == "active" else None),
        plans=_plans_payload(disc),
        trial={"text": c.trial_period_text(), "gb": c.TRIAL_GB, "traffic": c.trial_traffic_text()},
        payments=[{"order_id": p["order_id"], "plan": p["plan_key"], "amount": p["amount"], "method": p["method"],
                   "status": p["status"], "created_at": p["created_at"], "paid_at": p["paid_at"]} for p in pays],
        info={"brand": c.BRAND, "support": c.SUPPORT_URL, "channel": c.CHANNEL_URL,
              "privacy": "https://telegra.ph/Politika-konfidencialnosti-12-07-89",
              "terms": "https://telegra.ph/Polzovatelskoe-soglashenie-12-07-64",
              "shop": c.SHOP_URL, "pay_enabled": rp.ENABLED})

# ---------- действия ----------
async def _guard(request: Request, bucket: str, limit: int, window: int):
    """(user, error_response): общая проверка сессии, CSRF-заголовка и лимита частоты."""
    if not _csrf_ok(request): return None, _err("bad_request", 403)
    u = _session_user(request)
    if not u: return None, _err("unauthorized", 401)
    if _limited(f"{bucket}:{u['tg_id']}", limit, window):
        return None, _err("Слишком часто, подождите немного.", 429)
    return u, None

@router.post("/trial")
async def trial(request: Request):
    u, e = await _guard(request, "trial", 5, 300)
    if e: return e
    try:
        st, _ = await c.start_trial(u["tg_id"], u["username"])
    except Exception as ex:
        logging.exception("web trial %s", u["tg_id"])
        c.alert("trial", f"🔴 Не удалось выдать пробный период с сайта (tg {u['tg_id']}): {ex!r}")
        return _err("Сервер временно недоступен. Попытка не потрачена, повторите через минуту.", 502)
    msg = {"ok": "Пробный период активирован!", "used": "Пробный период уже был использован на этом аккаунте.",
           "active": "У вас уже есть активная подписка.", "banned": "Доступ заблокирован."}[st]
    return _ok(result=st, message=msg) if st in ("ok", "active") else _err(msg, 409)

@router.post("/promo")
async def promo(request: Request):
    u, e = await _guard(request, "promo", 15, 600)
    if e: return e
    code = str((await _body(request)).get("code", ""))[:64]
    if not code.strip(): return _err("Введите промокод.")
    try:
        st, u2, p = await c.redeem_promo(u["tg_id"], code)
    except Exception:
        logging.exception("web promo %s", u["tg_id"])
        return _err("Сервер временно недоступен. Код не потрачен, попробуйте через пару минут.", 502)
    msgs = {
        "ok": f"Промокод активирован! Добавлено дней: {p['days'] if p else ''}." if p else "Промокод активирован!",
        "ok_discount": f"Скидка -{p['discount_pct']}% активирована и применится к следующей оплате." if p else "Скидка активирована.",
        "discount_better": "У вас уже активна скидка не меньше. Код не потрачен.",
        "used_self": "Этот код уже активирован на вашем аккаунте.",
        "used": "Этот код уже использован.",
        "invalid": "Код не найден. Проверьте его и попробуйте ещё раз.",
        "banned": "Доступ заблокирован.",
        "throttled": "Слишком много неверных попыток. Попробуйте через 10 минут.",
    }
    good = st in ("ok", "ok_discount", "used_self")
    msg = msgs.get(st, "Не удалось активировать код.")
    return _ok(result=st, message=msg) if good else _err(msg, 400 if st == "invalid" else 409)

@router.post("/device/unbind")
async def device_unbind(request: Request):
    u, e = await _guard(request, "unbind", 20, 600)
    if e: return e
    h = str((await _body(request)).get("h", ""))[:16]
    d = c.unbind_device(u["tg_id"], h)
    if not d: return _err("Устройство не найдено — возможно, оно уже отвязано.", 404)
    return _ok(message="Устройство отвязано. Слот освободился — можно подключить другое.")

@router.post("/pay")
async def pay(request: Request):
    u, e = await _guard(request, "pay", 6, 600)
    if e: return e
    if not rp.ENABLED: return _err("Автооплата временно недоступна. Можно активировать промокод.", 503)
    body = await _body(request)
    key, how = str(body.get("key", "")), str(body.get("method", ""))
    if how not in rp.METHODS or not (key == "x" or key in c.PLANS): return _err("Тариф не найден.", 404)
    if u["status"] == "banned": return _err("Доступ заблокирован.", 403)
    if key == "x" and u["status"] != "active":
        return _err("Доп. устройство можно добавить только к активной подписке.", 409)
    if key == "x":
        title, base, days = "Доп. устройство (+1 слот)", c.EXTRA_DEVICE_RUB, c.EXTRA_DEVICE_DAYS
        devices = 1
    else:
        pl = c.PLANS[key]
        title, base, days, devices = f"{pl['devices']} устр. · {c.months_text(pl['months'])}", pl["price"], pl["days"], pl["devices"]
    price = c.apply_discount(base, u["discount_pct"] or 0)
    order_id = uuid.uuid4().hex
    c.create_payment_row(order_id, u["tg_id"], key, days, devices, price, how)
    try:
        d = await rp.create_payment(order_id, price, how, f"{c.BRAND}: {title} (сайт)", u["tg_id"])
    except Exception as ex:
        logging.exception("web rollypay create")
        c.mark_payment_failed(order_id)
        c.alert("rp_create", f"🔴 RollyPay (сайт): не удалось создать счёт: {ex!r}")
        return _err("Не удалось создать счёт, попробуйте через минуту.", 502)
    c.set_payment_link(order_id, d["payment_id"], d["pay_url"])
    return _ok(order_id=order_id, pay_url=d["pay_url"], amount=price, title=title, days=days)

@router.post("/pay/check")
async def pay_check(request: Request):
    u, e = await _guard(request, "paychk", 60, 600)
    if e: return e
    order_id = str((await _body(request)).get("order_id", ""))[:64]
    p = c.get_payment_row(order_id)
    if not p or p["tg_id"] != u["tg_id"]: return _err("Платёж не найден.", 404)
    if p["status"] == "paid": return _ok(status="paid")
    if p["status"] == "failed": return _ok(status="failed")
    try:
        info = await rp.get_payment(p["rp_payment_id"])
    except Exception:
        logging.exception("web rollypay status")
        return _ok(status="pending")
    st = info.get("status")
    try: paid = st == "paid" and float(info.get("amount")) + 0.001 >= float(p["amount"])
    except (TypeError, ValueError): paid = False
    if paid:
        from bot import finalize_payment                    # зачисление + уведомление в Telegram (идемпотентно)
        try: await finalize_payment(order_id)
        except Exception:
            logging.exception("web finalize")
            return _ok(status="delayed")
        return _ok(status="paid")
    if st in ("expired", "canceled"): return _ok(status=st)
    return _ok(status="pending")
