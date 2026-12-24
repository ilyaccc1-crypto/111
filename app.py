"""FastAPI-прослойка для Happ + запуск бота и фоновых задач в одном процессе.
Запуск: uvicorn app:app --env-file .env --host 127.0.0.1 --port 8000"""
import asyncio, base64, html, json, logging, os, re, time
from urllib.parse import quote, unquote
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
import core as c
import rollypay as rp
import web_cabinet as wc
from bot import bot, dp, dur, finalize_payment, notify_admins, send_db_backup, send_notice, setup_commands

logging.basicConfig(level=logging.INFO)

MSG = {
    "not_found": (404, "Подписка не найдена."),
    "banned": (403, "Доступ заблокирован."),
    "expired": (403, "Срок доступа истёк."),
    "device_limit": (403, "Достигнут лимит устройств."),
    "hwid_used": (403, "Пробный период для этого устройства уже использован."),
}

def status_sub(lines: list[str], title_suffix: str = "", announce: str = "") -> Response:
    """Отдаёт 200 и список заглушек вместо серверов, чтобы Happ показал статус прямо в списке локаций."""
    uris = [
        f"vless://00000000-0000-0000-0000-000000000000@127.0.0.1:443?encryption=none&type=tcp#{quote(line, safe='')}"
        for line in lines
    ]
    body = "\n".join(uris).encode("utf-8")
    raw_title = f"{c.BRAND} ({title_suffix})" if title_suffix else c.BRAND
    title = "base64:" + base64.b64encode(raw_title.encode("utf-8")).decode()
    ann = (announce or "ТГ: @hutzvpn_bot").strip()
    headers = {
        "profile-title": title,
        "support-url": c.SUPPORT_URL,
        "profile-update-interval": "1",
        "announce": "base64:" + base64.b64encode(ann.encode("utf-8")).decode(),
        "announce-url": "https://t.me/hutzvpn_bot",
        "content-type": "text/plain; charset=utf-8",
    }
    return Response(body, status_code=200, headers=headers)

def empty_sub() -> Response:
    """Подписка истекла / обнулена: показываем в Happ заглушки вместо серверов."""
    return status_sub(
        ["⛔ Подписка закончилась", "💳 Продлите в боте @hutzvpn_bot"],
        title_suffix="Нет подписки",
        announce="Подписка закончилась — продлите в @hutzvpn_bot",
    )

async def step(name: str, fn):
    """Шаг фонового цикла изолирован: сбой одного не блокирует остальные."""
    try: await fn()
    except Exception:
        logging.exception("background: %s", name)

async def job_expiring():
    for tg_id, left in c.notify_expiring():
        await send_notice(tg_id, f"⏳ Доступ к <b>{c.BRAND}</b> закончится через {dur(left)}. "
                                 "Продлите заранее, чтобы не потерять подключение.")

async def job_expired():
    for tg_id in await c.expire_due():
        await send_notice(tg_id, "⏱ Ваш доступ закончился. Продлите подписку, чтобы вернуться.")

async def job_traffic():
    for tg_id, used, limit in await c.notify_traffic():
        await send_notice(tg_id, f"📊 Использовано {c.NOTIFY_TRAFFIC_PCT:g}% трафика "
                                 f"({used / c.GB:.2f} из {limit / c.GB:.2f} ГБ). "
                                 "Когда лимит закончится, интернет через VPN перестанет работать")

async def job_backup():
    if c.BACKUP_HOURS <= 0 or not c.BACKUP_CHAT_ID: return
    if not c.db.execute("SELECT 1 FROM users LIMIT 1").fetchone(): return
    await send_db_backup(c.BACKUP_CHAT_ID, reason="Автобэкап")

async def background_loop():
    """Раз в минуту: напоминание «скоро конец» и истёкшие подписки; раз в 5 мин — трафик; раз в BACKUP_HOURS ч — бэкап БД."""
    tick = 0
    backup_every = max(1, int(c.BACKUP_HOURS * 60)) if c.BACKUP_HOURS > 0 else 0
    while True:
        await step("expiring", job_expiring)
        await step("expired", job_expired)
        if tick % 5 == 0: await step("traffic", job_traffic)
        if backup_every and tick > 0 and tick % backup_every == 0:
            await step("backup", job_backup)
        tick += 1
        await asyncio.sleep(60)

def _task_done(t: asyncio.Task):
    if not t.cancelled() and t.exception():
        logging.error("фоновая задача упала", exc_info=t.exception())
        asyncio.get_event_loop().create_task(notify_admins(f"🔴 Фоновая задача остановилась: {t.exception()!r}"))

@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.info("SQLite DB_PATH: %s", c.DB_PATH)
    try:
        synced = await c.sync_from_h1()
        logging.info("H1 sync on startup: %s", synced)
    except Exception:
        logging.exception("sync_from_h1")
    try: await setup_commands()
    except Exception: logging.exception("set_my_commands")
    tasks = [asyncio.create_task(dp.start_polling(bot, handle_signals=False)),
             asyncio.create_task(background_loop())]
    for t in tasks: t.add_done_callback(_task_done)
    yield
    for t in tasks: t.cancel()
    await bot.session.close()
    await c._http.aclose()

app = FastAPI(lifespan=lifespan)
app.include_router(wc.router)


_TRANSPORTS = {"grpc", "tcp", "xhttp", "splithttp", "ws", "websocket", "httpupgrade", "kcp", "h2", "quic"}

def _collect_protos(obj, out: set, depth: int = 0) -> None:
    """Собирает все транспорты (network/net/type/grpcSettings) по всему узлу, включая списки outbounds[]."""
    if depth > 8:
        return
    if isinstance(obj, list):
        for el in obj:
            _collect_protos(el, out, depth + 1)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in ("network", "net", "transport", "type") and isinstance(v, str) and v.strip().lower() in _TRANSPORTS:
                out.add(v.strip().lower())
            elif kl in ("grpcsettings", "grpc_settings"):
                out.add("grpc")
            if isinstance(v, (dict, list)):
                _collect_protos(v, out, depth + 1)

def _extract_proto_from_item(item) -> str:
    """'grpc', если ВСЕ найденные транспорты узла/группы gRPC; иначе первый найденный (или '')."""
    found: set = set()
    _collect_protos(item, found)
    if not found:
        return ""
    if found == {"grpc"}:
        return "grpc"
    found.discard("grpc")
    return sorted(found)[0] if found else "grpc"

def _extract_proto_from_uri(base_uri: str, remark: str = "") -> str:
    m = re.search(r"(?:[?&])(?:type|transport|net)=([^&#]+)", base_uri, flags=re.I)
    if m:
        return unquote(m.group(1)).strip().lower()
    m2 = re.search(r"\b(grpc|xhttp|tcp|ws|httpupgrade|kcp)\b", remark or "", flags=re.I)
    if m2:
        return m2.group(1).strip().lower()
    return ""

_COUNTRY_ISO = {
    "нидерланды": "NL", "финляндия": "FI", "германия": "DE", "швеция": "SE", "эстония": "EE",
    "польша": "PL", "сша": "US", "латвия": "LV", "литва": "LT", "франция": "FR", "казахстан": "KZ",
    "турция": "TR", "великобритания": "GB", "швейцария": "CH", "австрия": "AT", "чехия": "CZ",
    "армения": "AM", "грузия": "GE", "сербия": "RS", "болгария": "BG", "румыния": "RO",
    "норвегия": "NO", "испания": "ES", "италия": "IT", "япония": "JP", "сингапур": "SG",
}

def _clean_remark(name: str, proto: str = "") -> str:
    s = name.strip()
    if not s:
        return s

    # Переименовываем «Нидерланды #1 вход МСК» / «Финляндия #1 вход МСК» -> «Нидерланды #2» / «Финляндия #2»
    s = re.sub(r"([А-Яа-яЁёA-Za-z]+)\s*[#№]\s*1\s+(?:вход\s+)?МСК\b", r"\1 #2", s, flags=re.I)

    p_low = (proto or "").lower()
    is_grpc = ("grpc" in p_low) or bool(re.search(r"\bgrpc\b", s, flags=re.I))
    is_mobile = bool(re.search(
        r"мобильн\w*\s*связ\w*|wi-?fi\s*\+\s*моб\w*\s*связ\w*|билайн|через\s*москву|\bmob\b",
        s,
        flags=re.I,
    ))

    # Убираем точки "·" внутри названия, чтобы не было лишних точек между страной/номером/меткой
    s = re.sub(r"\s*·\s*", " ", s)

    # Снимаем любые существующие приписки Wi-Fi / вайфай
    s = re.sub(r"\s*[|/-]?\s*\(?\s*(?:wi-?fi|вайфай)\s*\+\s*", " ", s, flags=re.I)
    s = re.sub(r"\s*\+\s*\(?\s*(?:wi-?fi|вайфай)\s*\)?", "", s, flags=re.I)
    s = re.sub(r"\s*[|/-]?\s*\(?\s*(?:wi-?fi|вайфай)\s*\)?", "", s, flags=re.I)

    if is_mobile:
        for ru, iso in _COUNTRY_ISO.items():
            s = re.sub(rf"(?<!\w){ru}(?!\w)", iso, s, flags=re.I)
        s = re.sub(r"билайн\s*\(через\s*москву\)", "Мобильная связь", s, flags=re.I)
        s = re.sub(r"\(через\s*москву\)", "", s, flags=re.I)
        s = re.sub(r"билайн", "Мобильная связь", s, flags=re.I)

        s = re.sub(r"\s*мобильная\s+связь\s*", " ", s, flags=re.I)
        s = re.sub(r"\s{2,}", " ", s).strip()
        if is_grpc:
            s = f"{s} Wi-Fi + Мобильная связь"
        else:
            s = f"{s} Мобильная связь"
    else:
        if is_grpc:
            if "автовыбор" in s.lower():
                s = f"Wi-Fi {s}"
            else:
                s = f"{s} Wi-Fi"

    s = re.sub(r"\(\s*\)", "", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" -")
    return s

def _is_redundant_auto(name: str) -> bool:
    low = name.lower()
    # Удаляем дубли вида "Нидерланды #1 · авто (Билайн)", не трогая общий профиль "Автовыбор"
    return ("· авто" in low or "авто (" in low) and low != "автовыбор"

def _transform_json_node(item: dict) -> dict | None:
    # Поддерживаем и "remarks", и "tag" (если подписка отдаётся в формате sing-box / outbounds)
    name_key = None
    for k in ("remarks", "tag"):
        if isinstance(item.get(k), str) and item.get(k).strip():
            name_key = k
            break
    if not name_key:
        return item
    orig_name = item[name_key]
    if _is_redundant_auto(orig_name):
        return None
    p = _extract_proto_from_item(item)
    if "автовыбор" in orig_name.lower():
        # диагностика: структура узла без секретов (длинные строки заменены на "…")
        def _skel(o, d=0):
            if isinstance(o, dict): return {k: _skel(v, d + 1) for k, v in o.items()} if d < 7 else "{…}"
            if isinstance(o, list): return [_skel(v, d + 1) for v in o[:6]]
            return "…" if isinstance(o, str) and len(o) > 24 else o
        logging.info("AUTO node proto=%r skeleton=%s", p, json.dumps(_skel(item), ensure_ascii=False)[:3000])
    new_item = dict(item)
    new_item[name_key] = _clean_remark(orig_name, p)
    return new_item

def _clean_sub_body(body: bytes) -> bytes:
    """Убирает дубли '· авто (...)', форматирует метки Wi-Fi / Мобильная связь и сокращает страны на мобильных нодах."""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return body

    stripped = text.strip()
    # 1. JSON-подписка (массив или объект Xray / sing-box конфигов для Happ)
    if stripped.startswith(("[", "{")):
        try:
            data = json.loads(stripped)
            if isinstance(data, list):
                out = []
                for item in data:
                    if isinstance(item, dict):
                        res = _transform_json_node(item)
                        if res is not None:
                            out.append(res)
                    else:
                        out.append(item)
                return json.dumps(out, ensure_ascii=False).encode("utf-8")
            if isinstance(data, dict):
                if isinstance(data.get("outbounds"), list):
                    new_outbounds = []
                    for item in data["outbounds"]:
                        if isinstance(item, dict):
                            res = _transform_json_node(item)
                            if res is not None:
                                new_outbounds.append(res)
                        else:
                            new_outbounds.append(item)
                    data["outbounds"] = new_outbounds
                    return json.dumps(data, ensure_ascii=False).encode("utf-8")
                res = _transform_json_node(data)
                if res is not None:
                    return json.dumps(res, ensure_ascii=False).encode("utf-8")
        except Exception:
            logging.exception("clean_sub_body json failed")
            return body

    # 2. Список URI (обычный или base64)
    is_b64 = "://" not in stripped
    raw_lines_text = stripped
    if is_b64:
        try:
            pad = "=" * (-len(stripped) % 4)
            raw_lines_text = base64.b64decode((stripped + pad).replace("-", "+").replace("_", "/")).decode("utf-8")
        except Exception:
            return body

    out_lines = []
    changed = False
    for line in raw_lines_text.splitlines():
        s = line.strip()
        if not s or "#" not in s:
            out_lines.append(line)
            continue
        base_uri, frag = s.split("#", 1)
        remark = unquote(frag)
        if _is_redundant_auto(remark):
            changed = True
            continue
        new_remark = _clean_remark(remark, _extract_proto_from_uri(base_uri, remark))
        if new_remark != remark:
            changed = True
        out_lines.append(f"{base_uri}#{quote(new_remark, safe='')}")

    if not changed:
        return body
    res_text = "\n".join(out_lines)
    if is_b64:
        return base64.b64encode(res_text.encode("utf-8"))
    return res_text.encode("utf-8")

@app.get("/sub/{token}")
async def sub(token: str, request: Request):
    hwid = (request.headers.get("x-hwid") or "").strip()
    if not hwid:
        logging.info("sub %s…: нет x-hwid", token[:6])
        return PlainTextResponse("Откройте ссылку в приложении Happ.", status_code=400)
    u = None
    try:
        status, u = await c.resolve_sub(token, hwid, request.headers.get("x-device-model", ""),
                                        request.headers.get("x-device-os", ""))
        logging.info("sub %s… hwid=%s… -> %s", token[:6], hwid[:8], status)
        if status == "expired":
            return empty_sub()
        if status == "device_limit":
            return status_sub(
                ["⚠️ Превышен лимит устройств", "📱 Отвяжите лишнее или докупите слот в @hutzvpn_bot"],
                title_suffix="Лимит устройств",
                announce="Превышен лимит устройств — управление в @hutzvpn_bot",
            )
        if status == "hwid_used":
            return status_sub(
                ["⚠️ Пробный период уже использован", "💳 Оформите подписку в @hutzvpn_bot"],
                title_suffix="Тест использован",
                announce="Пробный период уже использован — тарифы в @hutzvpn_bot",
            )
        if status == "banned":
            return status_sub(
                ["⛔ Доступ заблокирован", "🆘 Поддержка: @hutzvpnbot"],
                title_suffix="Заблокирован",
                announce="Доступ заблокирован — обратитесь в поддержку",
            )
        if status != "ok":
            code, text = MSG[status]
            return PlainTextResponse(text, status_code=code)
        # если панель отвечает 404 (клиента удалили, а в БД он active) — пересоздаём его на оставшийся срок
        # и обновляем sub_url в БД, а не падаем с 502
        res = await c.fetch_sub_restoring(u, request.headers)
        if not res: return empty_sub()
        body, hdrs, u = res
        body = _clean_sub_body(body)
    except c.H1Error as e:
        tg_id = u["tg_id"] if u else "?"
        if e.status == 403:
            c.alert(f"sub403:{tg_id}", f"/sub 403 для tg {tg_id}: {e}")
            return status_sub(
                ["⚠️ Лимит трафика исчерпан", "💳 Продлите подписку в @hutzvpn_bot"],
                title_suffix="Лимит трафика",
                announce="Трафик закончился — продлите в @hutzvpn_bot",
            )
        logging.exception("sub failed (H1Error)")
        c.alert("sub", f"/sub ошибка панели для tg {tg_id}: {e!r}")
        return PlainTextResponse("Панель недоступна, повторите позже.", status_code=502)
    except Exception as e:
        tg_id = u["tg_id"] if u else "?"
        logging.exception("sub failed")
        c.alert("sub", f"/sub не смог получить подписку для tg {tg_id}: {e!r}")
        return PlainTextResponse("Панель недоступна, повторите позже.", status_code=502)
    is_unlimited = (not u["limit_bytes"] or u["limit_bytes"] >= 10000 * c.GB
                    or (u["plan"] == "paid" and (c.PAID_GB <= 0 or c.PAID_GB >= 10000))
                    or (u["plan"] == "trial" and (c.TRIAL_GB <= 0 or c.TRIAL_GB >= 10000)))
    if "subscription-userinfo" not in hdrs:
        try: used = await c.usage(u["key_id"])
        except Exception: used = 0
        total_val = 0 if is_unlimited else u["limit_bytes"]
        hdrs["subscription-userinfo"] = (f"upload=0; download={used}; total={total_val}; "
                                         f"expire={u['expires_at']}")
    elif is_unlimited:
        # total=0 в Happ отображается как безлимит (∞) вместо 1000GB / 10000GB
        hdrs["subscription-userinfo"] = re.sub(r"total=\d+", "total=0", hdrs["subscription-userinfo"])
    hdrs["profile-title"] = os.getenv("HAPP_TITLE", c.BRAND).strip()[:25]
    hdrs["support-url"] = c.SUPPORT_URL           # иконка поддержки внутри Happ
    hdrs["profile-update-interval"] = "1"         # автообновление раз в час
    ann = os.getenv("HAPP_ANNOUNCE", "ТГ: @hutzvpn_bot").strip()
    if ann:
        hdrs["announce"] = "base64:" + base64.b64encode(ann.encode("utf-8")).decode()
        hdrs["announce-url"] = "https://t.me/hutzvpn_bot"
    hdrs.setdefault("content-type", "text/plain; charset=utf-8")
    return Response(body, headers=hdrs)

@app.post("/webhook/rollypay")
async def webhook_rollypay(request: Request):
    raw = await request.body()                       # подпись считается по сырому телу
    if not rp.verify_signature(raw, request.headers.get("x-signature", ""), request.headers.get("x-timestamp", "")):
        logging.warning("rollypay webhook: неверная подпись")
        return PlainTextResponse("bad signature", status_code=403)
    try: d = json.loads(raw)
    except ValueError: return PlainTextResponse("bad json", status_code=400)
    if d.get("event_type") != "payment.paid" or d.get("status") != "paid":
        return PlainTextResponse("ok")               # прочие события (created/expired/underpaid…) — просто 2xx
    if d.get("test") and not rp.TEST_MODE:
        return PlainTextResponse("ok")               # тестовый платёж в боевом режиме не зачисляем
    p = c.get_payment_row(str(d.get("order_id", "")))
    if not p:
        logging.warning("rollypay webhook: неизвестный order_id %s", d.get("order_id"))
        return PlainTextResponse("ok")
    try: paid = float(d.get("amount", 0))
    except (TypeError, ValueError): paid = 0
    if paid + 0.001 < p["amount"]:                   # сумма в вебхуке меньше счёта — не зачисляем
        await notify_admins(f"⚠️ RollyPay: сумма {d.get('amount')} ≠ {p['amount']} по заказу {p['order_id']}")
        return PlainTextResponse("ok")
    try: await finalize_payment(p["order_id"])
    except Exception:
        logging.exception("webhook finalize")
        return PlainTextResponse("retry", status_code=500)   # RollyPay повторит доставку (панель недоступна)
    return PlainTextResponse("ok")

# ---------- /api/status: лёгкая проверка панели H1Cloud с кэшем в памяти ----------
_STATUS_TTL = 60  # секунд
_status_cache: dict = {"ts": None, "online": True}
_status_lock = asyncio.Lock()
_PANEL_URL_NAMES = ("H1_URL", "H1_BASE_URL", "H1_BASE", "H1_API_URL", "H1_HOST", "PANEL_URL", "PANEL_BASE_URL")

def _panel_url() -> str:
    """STATUS_URL из .env имеет приоритет; иначе берём адрес панели из core / окружения."""
    url = os.getenv("STATUS_URL", "").strip()
    if not url:
        for name in _PANEL_URL_NAMES:
            v = getattr(c, name, None) or os.getenv(name)
            if isinstance(v, str) and v.strip():
                url = v.strip()
                break
    if url and "://" not in url:
        url = "https://" + url
    return url

async def _probe_panel(url: str) -> bool:
    """Панель считается доступной, если она вообще ответила (любой HTTP < 500, в т.ч. 401/403/404)."""
    r = await c._http.get(url, timeout=5, follow_redirects=True)
    return r.status_code < 500

@app.get("/api/status", include_in_schema=False)
async def api_status():
    url = _panel_url()
    if not url:
        logging.warning("/api/status: адрес панели не найден (задайте STATUS_URL в .env)")
        return JSONResponse({"online": None}, status_code=503)
    def fresh() -> bool:
        ts = _status_cache["ts"]
        return ts is not None and time.monotonic() - ts < _STATUS_TTL
    if not fresh():
        async with _status_lock:
            if not fresh():                      # пока ждали лок, кто-то мог уже обновить кэш
                try: online = await _probe_panel(url)
                except Exception as e:
                    logging.warning("/api/status: панель недоступна: %r", e)
                    online = False
                _status_cache.update(ts=time.monotonic(), online=online)
    return JSONResponse({"online": bool(_status_cache["online"])},
                        headers={"Cache-Control": "public, max-age=30"})

# ---------- отзывы с сайта (только чтение; добавление — через Telegram-бота) ----------
@app.get("/api/reviews")
async def api_get_reviews():
    return JSONResponse(c.get_approved_reviews(limit=20))

OPEN_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#09090b"><meta name="color-scheme" content="dark"><title>__BRAND__</title>
<style>
:root{--text:#fafafa;--dim:rgba(250,250,250,.64);--muted:rgba(250,250,250,.42);--line:rgba(255,255,255,.08);--accent:#3b82f6;--spring:cubic-bezier(.22,1,.36,1)}
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
html{background:#09090b;-webkit-text-size-adjust:100%}
body{min-height:100vh;min-height:100dvh;display:grid;place-items:center;padding:24px 16px;color:var(--text);
font-family:-apple-system,BlinkMacSystemFont,"SF Pro Display","Inter","Segoe UI",Roboto,sans-serif;line-height:1.5;overflow-x:hidden;-webkit-font-smoothing:antialiased;
background-color:#09090b;background-image:radial-gradient(rgba(255,255,255,.085) 1px,transparent 1px);background-size:24px 24px;background-attachment:fixed}
.card{position:relative;width:min(460px,100%);border-radius:24px;padding:34px 28px 28px;text-align:center;background:#111114;border:1px solid var(--line);
transition:border-color .35s var(--spring),box-shadow .35s var(--spring);animation:in .8s var(--spring) both}
.card:hover{border-color:rgba(59,130,246,.5);box-shadow:0 0 0 1px rgba(59,130,246,.14),0 0 40px -10px rgba(59,130,246,.5)}
@keyframes in{from{opacity:0;transform:translate3d(0,18px,0)}to{opacity:1;transform:none}}
.brand{display:inline-flex;align-items:center;gap:10px;font-weight:700;font-size:17px;letter-spacing:-.02em}
.mark{width:32px;height:32px;border-radius:50%;display:grid;place-items:center;overflow:hidden}
.mark img{display:block;width:100%;height:100%;object-fit:cover}
h1{margin-top:22px;font-size:clamp(26px,7vw,32px);font-weight:750;letter-spacing:-.035em;line-height:1.1}
.sub{margin-top:10px;color:var(--dim);font-size:15px}
.actions{display:grid;gap:10px;margin-top:26px}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:9px;min-height:50px;width:100%;padding:13px 22px;font:inherit;font-weight:600;font-size:15.5px;letter-spacing:-.01em;color:var(--text);text-decoration:none;cursor:pointer;border-radius:12px;
border:1px solid rgba(255,255,255,.12);background:#18181b;transition:transform .4s var(--spring),background-color .3s,border-color .3s,box-shadow .3s;touch-action:manipulation;-webkit-tap-highlight-color:transparent}
.btn:hover{transform:translate3d(0,-2px,0);background:#222226;border-color:rgba(255,255,255,.22)}
.btn:active{transform:scale(.97);transition-duration:.14s}
.btn:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.btn.primary{background:#fff;color:#09090b;border-color:#fff}
.btn.primary:hover{background:#e4e4e7;border-color:#e4e4e7;box-shadow:0 0 28px -6px rgba(255,255,255,.35)}
.btn.sm{min-height:44px;font-size:14px;padding:10px 16px}
.btn.ok{border-color:var(--accent);background:rgba(59,130,246,.14)}
.link{margin-top:18px;padding:12px 14px;border-radius:12px;background:rgba(255,255,255,.03);border:1px solid var(--line);text-align:left}
code{display:block;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;color:#bfdbfe;word-break:break-all;user-select:all;-webkit-user-select:all}
.hint{margin-top:22px;color:var(--muted);font-size:13.5px}
.dl{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:12px}
.dl .btn{padding:10px 8px}
.toast{position:fixed;z-index:10;left:50%;bottom:calc(28px + env(safe-area-inset-bottom));padding:11px 20px;border-radius:999px;font-weight:600;font-size:14.5px;color:#fff;
border:1px solid rgba(59,130,246,.5);background:#111114;box-shadow:0 14px 36px rgba(0,0,0,.5);opacity:0;transform:translate3d(-50%,16px,0);pointer-events:none;transition:opacity .4s var(--spring),transform .5s var(--spring)}
.toast.show{opacity:1;transform:translate3d(-50%,0,0)}
@media(max-width:380px){.dl{grid-template-columns:1fr}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition-duration:.01ms!important}}
</style></head>
<body>
<main class="card">
<span class="brand"><span class="mark" aria-hidden="true"><img src="/logo.png" alt="" width="30" height="30"></span>__BRAND__</span>
<h1>Подписка готова</h1>
<p class="sub">Открываем Happ…</p>
<div class="actions">
<a class="btn primary" href="__DEEPLINK__">🚀 Открыть в Happ</a>
<button class="btn" type="button" id="copy">Скопировать ссылку</button>
</div>
<div class="link"><code id="sub">__SUB__</code></div>
<p class="hint">Не открылось? Установите Happ и добавьте подписку вручную по ссылке выше.</p>
<div class="dl" id="dl">
<a class="btn sm" data-os="ios" href="https://apps.apple.com/app/happ-proxy-utility/id6504287215" target="_blank" rel="noopener noreferrer">iOS</a>
<a class="btn sm" data-os="android" href="https://play.google.com/store/apps/developer?id=HappDev" target="_blank" rel="noopener noreferrer">Android</a>
<a class="btn sm" data-os="desktop" href="https://github.com/Happ-proxy/happ-desktop" target="_blank" rel="noopener noreferrer">Windows / macOS</a>
</div>
</main>
<div class="toast" id="toast" role="status" aria-live="polite">Скопировано</div>
<script>
(function(){
var SUB=__SUB_JS__, btn=document.getElementById('copy'), toast=document.getElementById('toast'), t1=0, t2=0;
function done(){
  toast.classList.add('show'); btn.classList.add('ok'); btn.textContent='Скопировано';
  clearTimeout(t1); clearTimeout(t2);
  t1=setTimeout(function(){toast.classList.remove('show')},1800);
  t2=setTimeout(function(){btn.classList.remove('ok'); btn.textContent='Скопировать ссылку'},2200);
}
function fallback(){
  var ta=document.createElement('textarea'); ta.value=SUB; ta.setAttribute('readonly','');
  ta.style.cssText='position:fixed;top:0;left:0;opacity:0'; document.body.appendChild(ta);
  ta.focus(); ta.select(); ta.setSelectionRange(0,ta.value.length);
  var ok=false; try{ok=document.execCommand('copy')}catch(e){}
  document.body.removeChild(ta); if(ok) done();
}
btn.addEventListener('click',function(){
  if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(SUB).then(done,fallback)}else{fallback()}
});
var ua=navigator.userAgent||'', pl=navigator.platform||'', os='desktop';
if(/iPhone|iPad|iPod/i.test(ua)||(pl==='MacIntel'&&navigator.maxTouchPoints>1)) os='ios';
else if(/Android/i.test(ua)) os='android';
var m=document.querySelector('#dl [data-os="'+os+'"]'); if(m) m.classList.add('primary');
setTimeout(function(){location.href=__DEEPLINK_JS__},50);
})();
</script></body></html>"""

@app.get("/open/{token}", response_class=HTMLResponse)
async def open_in_happ(token: str):
    if not c.db.execute("SELECT 1 FROM users WHERE token=?", (token,)).fetchone():
        return HTMLResponse("Не найдено", status_code=404)
    sub_link = f"{c.PUBLIC_URL}/sub/{token}"
    deeplink = f"happ://add/{sub_link}"
    js = lambda s: json.dumps(s).replace("</", "<\\/")      # безопасно для вставки в <script>
    page = (OPEN_PAGE.replace("__BRAND__", html.escape(c.BRAND))
            .replace("__DEEPLINK_JS__", js(deeplink)).replace("__SUB_JS__", js(sub_link))
            .replace("__DEEPLINK__", html.escape(deeplink)).replace("__SUB__", html.escape(sub_link)))
    return HTMLResponse(page)


_INDEX_HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")


_NO_CACHE = {"Cache-Control": "no-cache"}      # браузер/Telegram каждый раз спрашивает «не изменилось ли?» (ETag) — старая версия не залипает


@app.get("/", include_in_schema=False)
async def landing():
    if os.path.isfile(_INDEX_HTML):
        return FileResponse(_INDEX_HTML, headers=_NO_CACHE)
    return PlainTextResponse("index.html не найден", status_code=404)


_CABINET_HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cabinet.html")


@app.get("/cabinet", include_in_schema=False)
async def cabinet_page():
    if os.path.isfile(_CABINET_HTML):
        return FileResponse(_CABINET_HTML, headers=_NO_CACHE)
    return PlainTextResponse("cabinet.html не найден", status_code=404)


# ---------- иконки сайта (favicon) ----------
_HERE = os.path.dirname(os.path.abspath(__file__))
_ICONS = {"favicon.ico": "image/x-icon", "logo.png": "image/png", "favicon-32.png": "image/png",
          "favicon-192.png": "image/png", "favicon-512.png": "image/png", "apple-touch-icon.png": "image/png"}


def _icon_route(name: str, media: str):
    async def handler():
        p = os.path.join(_HERE, name)
        if os.path.isfile(p):
            return FileResponse(p, media_type=media, headers={"Cache-Control": "public, max-age=86400"})
        return PlainTextResponse(f"{name} не найден", status_code=404)
    return handler


for _n, _m in _ICONS.items():
    app.add_api_route(f"/{_n}", _icon_route(_n, _m), methods=["GET"], include_in_schema=False)


_OG_IMAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "og-image.png")


@app.get("/og-image.png", include_in_schema=False)
async def og_image():
    if os.path.isfile(_OG_IMAGE):
        return FileResponse(_OG_IMAGE, media_type="image/png")
    return PlainTextResponse("og-image.png не найден", status_code=404)


if __name__ == "__main__":   # python app.py — то же, что uvicorn app:app (на Bothost запускается именно так)
    import os, uvicorn
    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")))

