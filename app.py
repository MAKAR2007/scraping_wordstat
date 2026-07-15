# -*- coding: utf-8 -*-
"""
Веб-дашборд статистики ключевых слов Yandex Wordstat.

Бэкенд проксирует запросы к Yandex Search API, строго разбивает данные по
субъектам РФ (федеральные округа исключаются) и формирует выгрузку в Excel.
"""

import datetime as dt
import hmac
import io
import json
import os
import sqlite3
import sys
import threading

from flask import Flask, Response, jsonify, request, send_file

from months import last_n_months


def _load_dotenv():
    """Минимальная загрузка .env в окружение (без внешних зависимостей)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_dotenv()

import dataset
import region_weights
from regions import build_subject_index
from yandex_client import WordstatClient, YandexError

app = Flask(__name__, static_folder="static", static_url_path="")

# --- Опциональная защита входа (HTTP Basic Auth) ---------------------------
# Включается переменной окружения APP_PASSWORD. Логин — APP_USER (по умолч.
# "otp"). Без APP_PASSWORD сайт открыт (демо/локальная разработка). Защищает
# всё: и статику, и API. На публичном HTTP пароль идёт base64 — закрывайте
# сайт по HTTPS (см. deploy), чтобы креды не светились в открытом виде.
_AUTH_USER = os.environ.get("APP_USER", "otp").strip()
_AUTH_PASS = os.environ.get("APP_PASSWORD", "").strip()

# Админ-панель (/admin) закрыта СВОИМИ логином/паролем. Без ADMIN_PASSWORD
# панель недоступна (404), чтобы случайно не открыть статистику наружу.
_ADMIN_USER = os.environ.get("ADMIN_USER", "admin").strip()
_ADMIN_PASS = os.environ.get("ADMIN_PASSWORD", "").strip()


def _basic_ok(auth, user, password):
    if not auth or auth.type != "basic":
        return False
    # compare_digest — защита от тайминг-атак по подбору логина/пароля.
    user_ok = hmac.compare_digest(auth.username or "", user)
    pass_ok = hmac.compare_digest(auth.password or "", password)
    return user_ok and pass_ok


@app.before_request
def _require_auth():
    # /admin — отдельные креды, не зависящие от APP_PASSWORD.
    if request.path.startswith("/admin"):
        if not _ADMIN_PASS:
            return Response("Не найдено.", 404)
        if _basic_ok(request.authorization, _ADMIN_USER, _ADMIN_PASS):
            return None
        return Response(
            "Требуется авторизация администратора.", 401,
            {"WWW-Authenticate": 'Basic realm="Wordstat Admin", charset="UTF-8"'},
        )
    if not _AUTH_PASS:
        return None  # защита выключена — открытый доступ
    if _basic_ok(request.authorization, _AUTH_USER, _AUTH_PASS):
        return None
    return Response(
        "Требуется авторизация.", 401,
        {"WWW-Authenticate": 'Basic realm="Wordstat OTP", charset="UTF-8"'},
    )


# ------------------------------------------------ статистика использования --
# SQLite-журнал событий: визиты, поиски, выгрузки и каждый реальный вызов
# Wordstat API (для учёта квоты и денег). Файл usage.db в каталоге приложения,
# gitignored — переживает обновления кода (git reset --hard не трогает).
_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "usage.db")
_db_lock = threading.Lock()
# Тариф для оценки расходов: ₽ за 1000 вызовов Wordstat API. По тарифам
# Yandex AI Studio (июль 2026) Wordstat API в составе Search API бесплатен —
# платны только LLM-модели, поэтому дефолт 0. Если Yandex введет цену,
# задайте WORDSTAT_PRICE_RUB_PER_1000 в .env — админка пересчитает расходы.
_PRICE_PER_1000 = float(os.environ.get("WORDSTAT_PRICE_RUB_PER_1000", "0"))


def _db():
    conn = sqlite3.connect(_DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _init_stats():
    with _db() as c:
        c.execute(
            "CREATE TABLE IF NOT EXISTS events ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " ts TEXT NOT NULL, ip TEXT, kind TEXT NOT NULL, detail TEXT)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_events_kind ON events(kind)")
        # Кэш ответов Wordstat: месячные ряды меняются раз в месяц, а квота —
        # 100 запросов/час, поэтому реальные ответы кэшируются на сутки.
        c.execute(
            "CREATE TABLE IF NOT EXISTS api_cache ("
            " k TEXT PRIMARY KEY, ts TEXT NOT NULL, data TEXT NOT NULL)")


def _log_event(kind, detail=""):
    """Пишет событие; никогда не роняет запрос из-за статистики."""
    try:
        ip = (request.headers.get("X-Real-IP") or request.remote_addr or ""
              ) if request else ""
        with _db_lock, _db() as c:
            c.execute(
                "INSERT INTO events (ts, ip, kind, detail) VALUES (?,?,?,?)",
                (dt.datetime.now().isoformat(timespec="seconds"), ip,
                 kind, (detail or "")[:300]))
    except Exception:
        pass


_init_stats()

# Каждый реальный HTTP-вызов Wordstat учитывается в статистике расходов.
import yandex_client as _yc
_yc.set_stats_hook(lambda path: _log_event("api_call", path))

# Часовая квота Wordstat API (по умолчанию 100 запросов/час в AI Studio;
# можно поднять через квоты Yandex Cloud и переопределить в .env).
_API_HOUR_LIMIT = int(os.environ.get("WORDSTAT_HOUR_LIMIT", "100"))
_CACHE_TTL_HOURS = float(os.environ.get("WORDSTAT_CACHE_TTL_HOURS", "24"))


def _api_calls_last_hour():
    try:
        since = (dt.datetime.now() - dt.timedelta(hours=1)).isoformat(
            timespec="seconds")
        with _db() as c:
            return c.execute(
                "SELECT COUNT(*) FROM events WHERE kind='api_call' AND ts>=?",
                (since,)).fetchone()[0]
    except Exception:
        return 0


def _cache_get(key):
    try:
        with _db() as c:
            row = c.execute("SELECT ts, data FROM api_cache WHERE k=?",
                            (key,)).fetchone()
        if not row:
            return None
        age = dt.datetime.now() - dt.datetime.fromisoformat(row[0])
        if age.total_seconds() > _CACHE_TTL_HOURS * 3600:
            return None
        return json.loads(row[1])
    except Exception:
        return None


def _cache_put(key, value):
    try:
        with _db_lock, _db() as c:
            c.execute(
                "INSERT OR REPLACE INTO api_cache (k, ts, data) VALUES (?,?,?)",
                (key, dt.datetime.now().isoformat(timespec="seconds"),
                 json.dumps(value)))
    except Exception:
        pass


def _cached_monthly(client, phrase, keys, devices=None):
    """monthly_history со сквозным суточным кэшем (только реальные данные).

    Ключевая защита от часовой квоты: повторные поиски одной фразы не тратят
    ни одного вызова API и отвечают мгновенно.
    """
    if client.demo_mode:
        return client.monthly_history(phrase, keys, devices=devices)
    key = "mh|%s|%s|%s|%s" % (phrase.strip().lower(),
                              ",".join(devices or []), keys[0], keys[-1])
    hit = _cache_get(key)
    if hit is not None:
        return hit
    series = client.monthly_history(phrase, keys, devices=devices)
    _cache_put(key, series)
    return series


@app.after_request
def _cache_headers(resp):
    """HTML/JS/CSS — без кэша (чтобы после деплоя сразу подхватывалась свежая
    версия и не было «залипшего» старого app.js); тяжёлая статика (шрифты,
    chart.js, geojson) — кэшируется надолго."""
    path = request.path
    if "/vendor/" in path:
        resp.headers["Cache-Control"] = "public, max-age=2592000"  # 30 дней
    elif path == "/" or path.endswith((".html", ".js", ".css")):
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


# Индекс субъектов кэшируется на время жизни процесса.
_subject_index_cache = {"value": None}

# Если API ответил ошибкой — не мучаем его ретраями на каждый запрос,
# а на время уходим в локальные данные (предохранитель).
_api_down_until = {"t": 0.0}
_API_COOLDOWN = 120  # сек

# Короткие отображаемые имена для длинных объединений из дерева API.
_REGION_DISPLAY = {
    "Санкт-Петербург и Ленинградская область": "Санкт-Петербург и Лен. область",
    "Ханты-Мансийский автономный округ - Югра": "ХМАО — Югра",
    "Ямало-Ненецкий автономный округ": "ЯНАО",
    "Еврейская автономная область": "Еврейская АО",
    "Кемеровская область (Кузбасс)": "Кемеровская обл.",
}


def _region_display(name):
    """Отображаемое имя субъекта: словарь исключений + короткие типы
    («область» → «обл.», «Республика» → «Респ.»)."""
    if name in _REGION_DISPLAY:
        return _REGION_DISPLAY[name]
    short = name.replace(" область", " обл.").replace("Республика ", "Респ. ")
    return short


def get_subject_index(client):
    if _subject_index_cache["value"] is None:
        try:
            tree = client.get_regions_tree()
        except YandexError:
            tree = None
        _subject_index_cache["value"] = build_subject_index(tree)
    return _subject_index_cache["value"]


@app.route("/")
def index():
    _log_event("visit", request.headers.get("User-Agent", "")[:120])
    # send_static_file резолвит путь от root_path приложения (каталог app.py),
    # поэтому работает независимо от текущего рабочего каталога процесса.
    return app.send_static_file("index.html")


@app.route("/api/status")
def status():
    client = WordstatClient()
    used = _api_calls_last_hour()
    return jsonify({
        "demo": client.demo_mode,
        # Часовая квота Wordstat: сколько вызовов израсходовано за скользящий
        # час — фронт предупреждает заранее, не дожидаясь отказа API.
        "apiHour": {"used": used, "limit": _API_HOUR_LIMIT},
    })


@app.route("/api/products")
def products():
    """Фразы с реальными данными по тоталу РФ (из ручной выгрузки CSV)."""
    return jsonify({"phrases": dataset.known_phrases()})


# Ключевая ставка ЦБ РФ — автоподгрузка с cbr.ru, кэш на процесс.
_keyrate_cache = {"t": 0.0, "rates": None}
_KEYRATE_TTL = 6 * 3600


@app.route("/api/keyrate")
def keyrate():
    """Помесячная ключевая ставка ЦБ РФ (на конец месяца), автоматически с CBR."""
    import time as _time
    now = _time.time()
    if not _keyrate_cache["rates"] or now - _keyrate_cache["t"] > _KEYRATE_TTL:
        rates = _fetch_cbr_keyrate()
        if rates:
            _keyrate_cache["rates"] = rates
            _keyrate_cache["t"] = now
    rates = _keyrate_cache["rates"]
    return jsonify({"rates": rates or {}, "source": "cbr" if rates else "none"})


@app.route("/admin")
def admin_panel():
    """Админ-панель: статистика использования дашборда (свои логин/пароль).

    Показывает расход Wordstat API (количество и оценка в рублях), визиты по
    дням (сколько людей и когда), что ищут/выгружают и последние события.
    """
    import html as _html

    def q(sql, args=()):
        with _db() as c:
            return c.execute(sql, args).fetchall()

    today = dt.date.today().isoformat()
    week_ago = (dt.date.today() - dt.timedelta(days=7)).isoformat()

    def kpi_row(kind):
        total = q("SELECT COUNT(*) FROM events WHERE kind=?", (kind,))[0][0]
        today_n = q("SELECT COUNT(*) FROM events WHERE kind=? AND ts>=?",
                    (kind, today))[0][0]
        week_n = q("SELECT COUNT(*) FROM events WHERE kind=? AND ts>=?",
                   (kind, week_ago))[0][0]
        return total, week_n, today_n

    api_total, api_week, api_today = kpi_row("api_call")
    vis_total, vis_week, vis_today = kpi_row("visit")
    src_total, src_week, src_today = kpi_row("search")
    exp_total, exp_week, exp_today = kpi_row("export")
    rub = lambda n: ("%.2f" % (n / 1000.0 * _PRICE_PER_1000)).replace(".", ",")
    uniq_today = q("SELECT COUNT(DISTINCT ip) FROM events WHERE kind='visit' "
                   "AND ts>=?", (today,))[0][0]
    uniq_week = q("SELECT COUNT(DISTINCT ip) FROM events WHERE kind='visit' "
                  "AND ts>=?", (week_ago,))[0][0]

    days = q("SELECT substr(ts,1,10) d, "
             "SUM(kind='visit'), COUNT(DISTINCT CASE WHEN kind='visit' THEN ip END), "
             "SUM(kind='search'), SUM(kind='export'), SUM(kind='api_call') "
             "FROM events GROUP BY d ORDER BY d DESC LIMIT 14")
    phrases = q("SELECT detail, COUNT(*) n FROM events WHERE kind='search' "
                "GROUP BY detail ORDER BY n DESC LIMIT 15")
    recent = q("SELECT ts, ip, kind, detail FROM events "
               "WHERE kind!='api_call' ORDER BY id DESC LIMIT 50")

    e = _html.escape
    KIND_RU = {"visit": "визит", "search": "поиск", "export": "выгрузка Excel",
               "export_error": "ошибка выгрузки", "compare": "сравнение фраз",
               "brands": "банки (бренды)"}
    day_rows = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
        "<td>%s</td><td>%s ₽</td></tr>"
        % (e(d), v or 0, u or 0, s or 0, x or 0, a or 0, rub(a or 0))
        for d, v, u, s, x, a in days) or "<tr><td colspan=7>пока пусто</td></tr>"
    phrase_rows = "".join(
        "<tr><td>%s</td><td>%s</td></tr>" % (e(p or "—"), n)
        for p, n in phrases) or "<tr><td colspan=2>пока пусто</td></tr>"
    recent_rows = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
        % (e(ts.replace("T", " ")), e(ip or ""), e(KIND_RU.get(k, k)), e(d or ""))
        for ts, ip, k, d in recent) or "<tr><td colspan=4>пока пусто</td></tr>"

    page = """<!DOCTYPE html><html lang="ru"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Wordstat · Админ-панель</title><style>
body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#F4F6FA;
 color:#20262E;margin:0;padding:28px}
h1{font-size:22px;margin:0 0 4px}
.sub{color:#6B7280;font-size:13px;margin:0 0 22px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));
 gap:14px;margin-bottom:24px}
.card{background:#fff;border:1px solid #E6E9F0;border-radius:14px;padding:16px}
.card .l{font-size:12px;color:#6B7280;font-weight:700}
.card .v{font-size:24px;font-weight:800;margin:6px 0 2px}
.card .f{font-size:12px;color:#6B7280}
.panel{background:#fff;border:1px solid #E6E9F0;border-radius:14px;
 padding:18px;margin-bottom:20px}
h2{font-size:15px;margin:0 0 12px}
table{width:100%%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid #EEF1F6}
th{color:#6B7280;font-size:11px;text-transform:uppercase;letter-spacing:.4px}
.note{font-size:12px;color:#6B7280;margin-top:8px}
.g{color:#5F9A1E;font-weight:700}
</style></head><body>
<h1>Админ-панель · Аналитика Wordstat</h1>
<p class="sub">Статистика использования дашборда · тариф: %(tariff_note)s</p>
<div class="cards">
<div class="card"><div class="l">Квота API (скользящий час)</div><div class="v">%(api_hour)s / %(hour_limit)s</div><div class="f">лимит Yandex: %(hour_limit)s вызовов/час · кэш ответов 24 ч</div></div>
<div class="card"><div class="l">Вызовы Wordstat API</div><div class="v">%(api_total)s</div><div class="f">сегодня %(api_today)s · 7 дней %(api_week)s</div></div>
<div class="card"><div class="l">Расход на API (оценка)</div><div class="v g">%(rub_total)s</div><div class="f">%(rub_foot)s</div></div>
<div class="card"><div class="l">Визиты</div><div class="v">%(vis_total)s</div><div class="f">сегодня %(vis_today)s (уник. %(uniq_today)s) · 7 дней %(vis_week)s (уник. %(uniq_week)s)</div></div>
<div class="card"><div class="l">Поиски</div><div class="v">%(src_total)s</div><div class="f">сегодня %(src_today)s · 7 дней %(src_week)s</div></div>
<div class="card"><div class="l">Выгрузки Excel</div><div class="v">%(exp_total)s</div><div class="f">сегодня %(exp_today)s · 7 дней %(exp_week)s</div></div>
</div>
<div class="panel"><h2>По дням (последние 14)</h2>
<table><tr><th>Дата</th><th>Визиты</th><th>Уник. IP</th><th>Поиски</th><th>Выгрузки</th><th>API-вызовы</th><th>Расход</th></tr>%(day_rows)s</table></div>
<div class="panel"><h2>Что ищут (топ-15 фраз)</h2>
<table><tr><th>Фраза</th><th>Раз</th></tr>%(phrase_rows)s</table></div>
<div class="panel"><h2>Последние события (без API-вызовов)</h2>
<table><tr><th>Когда</th><th>IP</th><th>Событие</th><th>Детали</th></tr>%(recent_rows)s</table>
<p class="note">Журнал хранится в usage.db рядом с приложением и переживает обновления кода.</p></div>
</body></html>""" % {
        "tariff_note": (
            "Wordstat API в Yandex AI Studio сейчас бесплатен — расход 0 ₽ "
            "(если Yandex введет цену: WORDSTAT_PRICE_RUB_PER_1000 в .env)"
            if _PRICE_PER_1000 == 0 else
            ("%g" % _PRICE_PER_1000).replace(".", ",") +
            " ₽ за 1000 вызовов API (WORDSTAT_PRICE_RUB_PER_1000 в .env)"),
        "api_total": api_total, "api_today": api_today, "api_week": api_week,
        "api_hour": _api_calls_last_hour(), "hour_limit": _API_HOUR_LIMIT,
        "rub_total": ("бесплатно" if _PRICE_PER_1000 == 0
                      else rub(api_total) + " ₽"),
        "rub_foot": ("тариф AI Studio: 0 ₽ за вызов" if _PRICE_PER_1000 == 0
                     else "сегодня %s ₽ · 7 дней %s ₽"
                     % (rub(api_today), rub(api_week))),
        "vis_total": vis_total, "vis_today": vis_today, "vis_week": vis_week,
        "uniq_today": uniq_today, "uniq_week": uniq_week,
        "src_total": src_total, "src_today": src_today, "src_week": src_week,
        "exp_total": exp_total, "exp_today": exp_today, "exp_week": exp_week,
        "day_rows": day_rows, "phrase_rows": phrase_rows,
        "recent_rows": recent_rows,
    }
    return Response(page, mimetype="text/html; charset=utf-8")


@app.route("/api/search", methods=["POST"])
def search():
    payload = request.get_json(force=True, silent=True) or {}
    phrase = (payload.get("phrase") or "").strip()
    if not phrase:
        return jsonify({"error": "Не задана ключевая фраза"}), 400
    # Если пользователь сам дописал «ОТП» (например «Дебетовые карты ОТП»),
    # отрезаем — рыночная фраза идёт в API без него, а брендовая строится как
    # «<фраза> ОТП». Иначе к API улетело бы «… ОТП ОТП» и все поехало бы.
    phrase = _strip_otp_suffix(phrase)
    _log_event("search", phrase)

    devices = payload.get("devices") or None
    import time as _time
    cooled = _time.time() < _api_down_until["t"]
    client = WordstatClient(force_demo=cooled)
    index = get_subject_index(client)

    try:
        key, base, otp_name, hist, year, _my, _oy = \
            _phrase_history(phrase, devices, client, index)
    except YandexError as exc:
        # API недоступен (квота/сеть) — не роняем сайт, а откатываемся на
        # модельные данные. Фолбэк логируется, а фронт показывает заметный
        # предупреждающий баннер (demo=true в ответе) — молча синтетика
        # пользователю не отдается.
        app.logger.warning("Поиск ушел в модельные данные: %s", exc)
        _log_event("api_fallback", "search «%s»: %s" % (phrase, str(exc)[:180]))
        _api_down_until["t"] = _time.time() + _API_COOLDOWN
        client = WordstatClient(force_demo=True)
        key, base, otp_name, hist, year, _my, _oy = \
            _phrase_history(phrase, devices, client, index)

    # Регионы (числа/доли/лидеры) считаются на клиенте под выбранный период.
    # Рабочий режим: веса = реальное распределение фразы по субъектам из API;
    # демо (или сбой API): модель по населению/спросу.
    subjects = None
    if not client.demo_mode:
        subjects = _live_subjects(client, base, devices, index)
    if subjects is None:
        names = list(index["subjects"].values())
        ws = region_weights.weights_for(names)
        subjects = [{"id": sid, "name": name, "weight": w}
                    for (sid, name), w in zip(index["subjects"].items(), ws)]
    # Короткие отображаемые имена для длинных объединений API.
    for s in subjects:
        s["name"] = _region_display(s["name"])

    # Конкурентный анализ: бренды в категории (масштаб по устройству как у ОТП).
    of = _device_factors(devices)[1]
    competitors = []
    for brand in dataset.competitor_series(key):
        competitors.append({
            "brand": brand["brand"], "isOtp": brand["isOtp"],
            "series": [int(round(v * of)) for v in brand["series"]],
        })

    # Источник: реальная выгрузка (CSV) для известных продуктов, иначе — демо.
    source = "csv" if (client.demo_mode and dataset.lookup(phrase)) else (
        "api" if not client.demo_mode else "synthetic")

    # Реальный мобильный срез (для графика «Mobile-запросы»): только в рабочем
    # режиме и только когда выбраны «Все устройства» (иначе знаменатель не ALL).
    # Числитель ОТП — тот же брендовый ряд (прямые + косвенные), что и в доле,
    # иначе мобильный % считался бы от другого множества запросов.
    mobile = None
    if not client.demo_mode and _api_devices(devices) is None:
        try:
            mobile = {
                "market": _cached_monthly(client, base, hist["keys"],
                                          devices=["DEVICE_PHONE"]),
                # Мобильность бренда оценивается по основной формулировке
                # (97%+ объема) — полный пул на срезе устройств не оправдывает
                # расход часовой квоты API.
                "otp": _cached_monthly(
                    client,
                    "%s %s" % ((_otp_pool(base) or [base])[0],
                               OTP_BRAND_MARKERS[0]),
                    hist["keys"], devices=["DEVICE_PHONE"]),
            }
        except YandexError:
            mobile = None

    return jsonify({
        "marketPhrase": base,
        "otpPhrase": otp_name,
        "demo": client.demo_mode,
        "source": source,
        "queryPhrase": phrase,
        "knownPhrases": dataset.known_phrases(),
        "year": year,
        "subjects": subjects,
        "competitors": competitors,
        # Реальный брендовый спрос «ОТП Банк» (для SoS-аналитики банков):
        # демо — из выгрузки CSV, рабочий режим — из API за те же 48 месяцев.
        "brandOtp": _brand_otp_series(client, hist),
        # Мобильный срез рынка и ОТП (только рабочий режим, «Все устройства»).
        "mobile": mobile,
        "dynamics": hist,            # полная месячная история {keys,labels,market,otp}
        # Нотация брендового подсчета: какие маркеры входят в «запросы к ОТП».
        "otpNotation": OTP_BRAND_MARKERS,
        # Пул формулировок продукта, вошедших в брендовый числитель (B2B).
        "otpPool": _otp_pool(base) or [],
        "excluded": {
            "federalDistricts": len(index["federal_districts"]),
            "note": "Федеральные округа и зарубежные регионы исключены.",
        },
    })


@app.route("/api/compare", methods=["POST"])
def compare():
    """Сравнение динамики нескольких фраз (2–5) на одном ряду месяцев.

    Возвращает {labels, keys, series:[{phrase, monthly, total, source}], demo}.
    Известные продукты в демо-режиме отдают реальные данные из CSV.
    """
    import time as _time

    payload = request.get_json(force=True, silent=True) or {}
    phrases, seen = [], set()
    for raw in payload.get("phrases") or []:
        p = (raw or "").strip()
        low = p.lower()
        if p and low not in seen:
            seen.add(low)
            phrases.append(p)
    phrases = phrases[:5]
    if len(phrases) < 2:
        return jsonify({"error": "Введите минимум 2 разные фразы"}), 400
    _log_event("compare", " | ".join(phrases))

    devices = payload.get("devices") or None
    try:
        n = int(payload.get("months") or 24)
    except (TypeError, ValueError):
        n = 24
    n = max(6, min(n, 48))
    win = last_n_months(n)
    keys, labels = win["keys"], win["labels"]

    cooled = _time.time() < _api_down_until["t"]
    client = WordstatClient(force_demo=cooled)

    series = []
    for ph in phrases:
        try:
            monthly = _compare_series(ph, keys, devices, client)
        except YandexError:
            # API упал — уходим в кулдаун и считаем всё остальное локально,
            # чтобы сравнение не падало целиком из-за одной фразы.
            _api_down_until["t"] = _time.time() + _API_COOLDOWN
            client = WordstatClient(force_demo=True)
            monthly = _compare_series(ph, keys, devices, client)
        src = "csv" if (client.demo_mode and dataset.lookup(ph)) else (
            "api" if not client.demo_mode else "synthetic")
        series.append({"phrase": ph, "monthly": monthly,
                       "total": int(sum(monthly)), "source": src})

    return jsonify({"labels": labels, "keys": keys, "series": series,
                    "demo": client.demo_mode})


@app.route("/api/compare/export", methods=["POST"])
def compare_export():
    """Excel-выгрузка сравнения: один лист (период × фразы) + график."""
    payload = request.get_json(force=True, silent=True) or {}
    labels = payload.get("labels") or []
    series = payload.get("series") or []
    buffer = _build_compare_workbook(labels, series)
    return send_file(
        buffer, as_attachment=True, download_name="wordstat_compare.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument."
                 "spreadsheetml.sheet",
    )


@app.route("/api/brands", methods=["POST"])
def brands():
    """Месячные ряды брендового спроса по банкам (за 48 мес.), из API.

    queries — список брендовых запросов («Сбербанк», «Газпромбанк», …).
    Возвращает {keys, series:[{query, monthly}], demo}. Спрос на бренд банка не
    зависит от анализируемой фразы, поэтому фронт кэширует результат и
    дозапрашивает только при изменении списка банков.
    """
    import time as _time

    payload = request.get_json(force=True, silent=True) or {}
    queries, seen = [], set()
    for raw in payload.get("queries") or []:
        q = (raw or "").strip()
        low = q.lower()
        if q and low not in seen:
            seen.add(low)
            queries.append(q)
    queries = queries[:15]
    if not queries:
        return jsonify({"error": "Не заданы бренды"}), 400
    _log_event("brands", " | ".join(queries))

    win = last_n_months(48)
    keys = win["keys"]
    cooled = _time.time() < _api_down_until["t"]
    client = WordstatClient(force_demo=cooled)

    series = []
    for q in queries:
        try:
            monthly = _cached_monthly(client, q, keys)
        except YandexError as exc:
            _api_down_until["t"] = _time.time() + _API_COOLDOWN
            _log_event("api_fallback", "brands: %s" % str(exc)[:200])
            client = WordstatClient(force_demo=True)
            monthly = client.monthly_history(q, keys)
        series.append({"query": q, "monthly": [int(v) for v in monthly]})

    return jsonify({"keys": keys, "series": series, "demo": client.demo_mode})


def _json_body():
    """JSON-тело запроса; поддерживает gzip-сжатое (X-Body-Encoding: gzip
    или магические байты gzip). Ошибки разбора дают {} — не 500."""
    import gzip as _gz
    import json as _json
    raw = request.get_data() or b""
    if (request.headers.get("X-Body-Encoding") == "gzip"
            or raw[:2] == b"\x1f\x8b"):
        try:
            raw = _gz.decompress(raw)
        except Exception:
            pass
    try:
        return _json.loads(raw.decode("utf-8")) or {}
    except Exception:
        return {}


@app.route("/api/export", methods=["POST"])
def export_excel():
    """Расширенная выгрузка: Сводка (KPI + выводы), Динамика, Регионы,
    Конкуренты, Сезонность — все, что видно на дашборде.

    Экспорт не должен падать никогда: при любой ошибке сборки полного файла
    отдаём упрощённую книгу (Сводка + Динамика) вместо HTTP 500 — пользователь
    в любом случае получает валидный .xlsx.

    Тело запроса может приходить gzip-сжатым (заголовок X-Body-Encoding: gzip):
    клиент сжимает полный payload до размера обычного поиска, чтобы корпоративные
    фильтры, режущие большие POST, пропускали полную выгрузку.
    """
    payload = _json_body()
    phrase = (payload.get("phrase") or "запрос").strip()
    _log_event("export", phrase)
    try:
        buffer = _build_workbook(payload)
    except Exception as exc:  # noqa: BLE001 — деградируем, но не 500
        app.logger.exception("Полный экспорт упал, собираю упрощённый: %s", exc)
        _log_event("export_error", "%s: %s" % (type(exc).__name__, exc))
        buffer = _build_fallback_workbook(payload)
    filename = "wordstat_%s.xlsx" % _safe_name(phrase)
    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument."
                  "spreadsheetml.sheet",
    )


def _build_fallback_workbook(p):
    """Минимальная, но гарантированно собираемая книга: Сводка + Динамика."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Сводка"
    ws["A1"] = "Аналитика Wordstat"
    ws["A2"] = "Фраза: %s" % (p.get("phrase") or "")
    ws["A4"] = ("Часть данных не удалось включить в расширенный отчет — "
                "ниже базовая выгрузка динамики.")
    dyn = p.get("dynamics") or {}
    labels = dyn.get("labels") or []
    market = dyn.get("market") or []
    otp = dyn.get("otp") or []
    if labels:
        ws2 = wb.create_sheet("Динамика")
        ws2.append(["Период", "Рынок, запросов", "ОТП, запросов"])
        for i, lab in enumerate(labels):
            ws2.append([
                lab,
                market[i] if i < len(market) else None,
                otp[i] if i < len(otp) else None,
            ])
    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer


# ----------------------------------------------------------- helpers ---
# Доли устройств (демо): «Все устройства» = полный тотал (совпадает с CSV),
# остальные — детерминированная доля рынка/ОТП, чтобы селектор реально менял
# цифры. ОТП слегка иначе распределён по устройствам, чем рынок.
_DEVICE_FACTORS = {
    "DEVICE_ALL": (1.0, 1.0),
    "DEVICE_DESKTOP": (0.42, 0.36),
    "DEVICE_PHONE": (0.50, 0.57),
    "DEVICE_TABLET": (0.08, 0.07),
}


def _device_factors(devices):
    if not devices:
        return (1.0, 1.0)
    return _DEVICE_FACTORS.get(str(devices[0]).upper(), (1.0, 1.0))


def _api_devices(devices):
    """Devices для API: None = все устройства (DEVICE_ALL не передаём)."""
    if not devices:
        return None
    d = [str(x).upper() for x in devices if x]
    if not d or d == ["DEVICE_ALL"]:
        return None
    return d


def _fetch_cbr_keyrate():
    """Помесячная ключевая ставка ЦБ РФ (на конец месяца) из SOAP-сервиса CBR.

    Возвращает {"YYYY-MM": ставка}, forward-fill по месяцам от 2021-01 до
    текущего. None — если cbr.ru недоступен (тогда фронт берёт свой запас).
    """
    import calendar
    import datetime as _dt
    import urllib.error
    import urllib.request
    import xml.etree.ElementTree as ET

    today = _dt.date.today()
    envelope = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        '<soap:Body><KeyRate xmlns="http://web.cbr.ru/">'
        '<fromDate>2021-01-01</fromDate><ToDate>%s</ToDate>'
        '</KeyRate></soap:Body></soap:Envelope>' % today.strftime("%Y-%m-%d")
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://www.cbr.ru/DailyInfoWebServ/DailyInfo.asmx", data=envelope,
        headers={"Content-Type": "text/xml; charset=utf-8",
                 "SOAPAction": "http://web.cbr.ru/KeyRate"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            root = ET.fromstring(resp.read())
    except (urllib.error.URLError, OSError, ET.ParseError):
        return None

    local = lambda tag: tag.rsplit("}", 1)[-1]
    points = []
    for kr in root.iter():
        if local(kr.tag) != "KR":
            continue
        dt = rate = None
        for ch in kr:
            t = local(ch.tag)
            if t == "DT":
                dt = (ch.text or "")[:10]
            elif t == "Rate":
                try:
                    rate = float((ch.text or "").replace(",", "."))
                except ValueError:
                    rate = None
        if dt and rate is not None:
            points.append((dt, rate))
    if not points:
        return None
    points.sort()

    rates, last, pi = {}, None, 0
    y, m = 2021, 1
    while (y, m) <= (today.year, today.month):
        eom = "%04d-%02d-%02d" % (y, m, calendar.monthrange(y, m)[1])
        while pi < len(points) and points[pi][0] <= eom:
            last = points[pi][1]
            pi += 1
        if last is not None:
            rates["%04d-%02d" % (y, m)] = last
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return rates or None


def _strip_otp_suffix(phrase):
    """Убирает хвостовое «ОТП»/«otp» из фразы (регистронезависимо).

    «Дебетовые карты ОТП» → «Дебетовые карты». Внутренние «ОТП» не трогаем.
    """
    import re
    return re.sub(r"\s+отп\s*$", "", phrase, flags=re.IGNORECASE).strip() or phrase


# Брендовые маркеры ОТП для подсчета доли, включая КОСВЕННЫЕ запросы.
# Нотация выведена из ручных выгрузок Директа (листы «(бренд)» файлов
# ВЭД/РКО): 5 маркеров покрывают 99,8% объема брендовых показов.
# Семантика Wordstat: фраза «X отп» считает ВСЕ запросы, содержащие слова X
# и «отп» в любых словоформах, любом порядке и с любыми доп. словами —
# т.е. «отп банк X», «X в отп банке» и т.п. уже входят в первый маркер.
# Оператор | API не поддерживает (проверено: 400 Invalid query), поэтому
# варианты суммируются отдельными запросами. Пересечения маркеров (запрос
# сразу с «отп» и «otp») статистически ничтожны.
OTP_BRAND_MARKERS = ["отп", "otp", "otpbank", "отпбанк", "опт банк"]

# Пулы формулировок B2B-продуктов — по образцу ручных выгрузок Директа:
# в файле «ВЭД (бренд)» большинство брендовых запросов сформулированы через
# «валютный контроль»/«валютный счет», а не через слово «вэд»; в «РКО» —
# через «расчетный счет». Дословный поиск фразы занижал бы бренд-пул до нуля.
# Минус-слова API игнорирует (проверено), поэтому формулировки подобраны
# почти непересекающимися; редкие пересечения (запрос сразу с двумя
# формулировками) учитываются в каждой — вклад <3% объема.
OTP_PRODUCT_POOLS = [
    # (все подстроки-триггеры в анализируемой фразе) -> пул формулировок
    (("вэд",), ["вэд", "валютный контроль", "валютный счет", "валютные переводы"]),
    (("валютн",), ["валютный контроль", "валютный счет", "вэд", "валютные переводы"]),
    (("эквайринг",), ["эквайринг", "платежный терминал", "прием платежей"]),
    (("кредит", "бизнес"), ["кредит для бизнеса", "кредит для ип",
                            "кредит для ооо", "кредит для юридических лиц"]),
    (("кредит", "юридическ"), ["кредит для юридических лиц", "кредит для бизнеса",
                               "кредит для ип", "кредит для ооо"]),
    (("кредит", "ип"), ["кредит для ип", "кредит для бизнеса", "кредит для ооо"]),
    (("рко",), ["рко", "расчетный счет"]),
    (("расчетн", "счет"), ["расчетный счет", "рко"]),
    (("регистрац", "бизнес"), ["регистрация бизнеса", "регистрация ип",
                               "регистрация ооо", "открыть ип", "открыть ооо"]),
    (("регистрац", "ип"), ["регистрация ип", "регистрация бизнеса", "открыть ип"]),
    (("регистрац", "ооо"), ["регистрация ооо", "регистрация бизнеса", "открыть ооо"]),
    (("вклад", "бизнес"), ["вклад для бизнеса", "депозит для бизнеса",
                           "депозит для юридических лиц"]),
    (("депозит", "бизнес"), ["депозит для бизнеса", "вклад для бизнеса",
                             "депозит для юридических лиц"]),
    (("депозит", "юридическ"), ["депозит для юридических лиц", "депозит для бизнеса",
                                "вклад для бизнеса"]),
    (("офд",), ["офд", "онлайн касса"]),
]


def _otp_pool(phrase):
    """Пул формулировок продукта для анализируемой фразы (или None)."""
    p = (phrase or "").lower().replace("ё", "е")
    for triggers, pool in OTP_PRODUCT_POOLS:
        if all(t in p for t in triggers):
            return pool
    return None


def _otp_series(phrase, keys, devices, client):
    """Месячный ряд брендового спроса ОТП по фразе: прямые + косвенные.

    Числитель доли складывается из:
    1) основного маркера «отп» по каждой формулировке продуктового пула
       (для B2B-продуктов из OTP_PRODUCT_POOLS; без пула — по самой фразе);
    2) редких маркеров (латиница/слитно/опечатка, ~2% объема) по исходной
       фразе.
    Все ряды идут через суточный кэш. Сбой второстепенной формулировки или
    редкого маркера не роняет поиск в демо — слагаемое пропускается;
    обязательна только первая формулировка с маркером «отп».
    """
    pool = _otp_pool(phrase) or [phrase]
    total = [0] * len(keys)

    def add(query, required):
        try:
            series = _cached_monthly(client, query, keys, devices=devices)
        except YandexError:
            if required:
                raise  # без основного слагаемого брендовый ряд не имеет смысла
            _log_event("marker_skip", query)
            return
        for i, v in enumerate(series):
            total[i] += int(v or 0)

    for n, item in enumerate(pool):
        add("%s %s" % (item, OTP_BRAND_MARKERS[0]), required=(n == 0))
    for marker in OTP_BRAND_MARKERS[1:]:
        add("%s %s" % (phrase, marker), required=False)
    return total


def _phrase_history(phrase, devices, client, index):
    """Единый источник данных по фразе.

    Возвращает (key, base, otpName, hist, year, market_year, otp_year), где
    hist — полная месячная история {keys,labels,market,otp}, а *_year — суммы
    за последний полный календарный год.

    Рабочий режим (есть ключ API): обе истории берутся из Wordstat API за
    48 месяцев, срез по устройствам делает сам API. Демо: известные продукты —
    из CSV, остальные — синтетика; устройства масштабируются множителями.
    """
    ds_key = dataset.lookup(phrase) if client.demo_mode else None
    if ds_key:
        mf, of = _device_factors(devices)
        product = dataset.product(ds_key)
        h = dataset.history(ds_key)
        keys, labels = h["keys"], h["labels"]
        market = [int(round(v * mf)) for v in h["market"]]
        otp = [int(round(v * of)) for v in h["otp"]]
        key, base, otp_name = ds_key, product["base"], product["otpName"]
    else:
        otp_phrase = phrase + " ОТП"
        win = last_n_months(48)
        keys, labels = win["keys"], win["labels"]
        if client.demo_mode:
            mf, of = _device_factors(devices)
            market = [int(round(v * mf)) for v in client.monthly_history(phrase, keys)]
            otp = [int(round(v * of)) for v in client.monthly_history(otp_phrase, keys)]
        else:
            dv = _api_devices(devices)
            market = _cached_monthly(client, phrase, keys, devices=dv)
            # Брендовый ряд = прямые + косвенные запросы (см. OTP_BRAND_MARKERS).
            otp = _otp_series(phrase, keys, dv, client)
        key, base, otp_name = phrase, phrase, otp_phrase

    hist = {"keys": keys, "labels": labels, "market": market, "otp": otp}
    year, my, oy = dataset.year_totals_from_series(keys, market, otp)
    return key, base, otp_name, hist, year, my, oy


def _compare_series(phrase, keys, devices, client):
    """Месячный ряд «рынок» по фразе, выровненный по keys.

    Демо + известный продукт → реальный ряд из CSV (с поправкой на устройство);
    демо + неизвестная фраза → синтетика; рабочий режим → реальный API.
    """
    ds_key = dataset.lookup(phrase) if client.demo_mode else None
    if ds_key:
        mf, _of = _device_factors(devices)
        h = dataset.history(ds_key)
        by = dict(zip(h["keys"], h["market"]))
        return [int(round(by.get(k, 0) * mf)) for k in keys]
    if client.demo_mode:
        mf, _of = _device_factors(devices)
        return [int(round(v * mf)) for v in client.monthly_history(phrase, keys)]
    return _cached_monthly(client, phrase, keys, devices=_api_devices(devices))


def _brand_otp_series(client, hist):
    """Брендовый спрос «ОТП Банк» по месяцам hist["keys"] (для SoS-блока)."""
    if client.demo_mode:
        return dataset.otp_brand_series()
    try:
        return _cached_monthly(client, "ОТП Банк", hist["keys"])
    except YandexError:
        return []


def _live_subjects(client, phrase, devices, index):
    """Реальные веса субъектов РФ: распределение фразы по регионам из API.

    Ответ кэшируется на сутки (как и месячные ряды). Возвращает None при
    ошибке API или пустом распределении — тогда вызывающий код откатывается
    на модельные веса.
    """
    dv = _api_devices(devices)
    ckey = "rd|%s|%s" % (phrase.strip().lower(), ",".join(dv or []))
    resp = None if client.demo_mode else _cache_get(ckey)
    if resp is None:
        try:
            resp = client.get_regions_distribution(phrase, devices=dv)
        except YandexError:
            return None
        if not client.demo_mode:
            _cache_put(ckey, resp)
    counts = {}
    for r in resp.get("results") or []:
        rid = str(r.get("region"))
        if rid in index["subjects"]:
            counts[rid] = counts.get(rid, 0) + _safe_int(r.get("count"))
    total = sum(counts.values())
    if not total:
        return None
    return [{"id": sid, "name": name, "weight": counts.get(sid, 0) / total}
            for sid, name in index["subjects"].items()]


def _merge_regions(market_regions, otp_regions):
    """Сводит распределения рынка и ОТП в строки по субъектам РФ.

    Для каждого региона: market/otp (абсолют), marketShare/otpShare (доля
    внутри своего набора) и penetration — доля ОТП от рынка в этом регионе.
    """
    otp_by_id = {r["id"]: r for r in otp_regions}
    total_m = sum(r["count"] for r in market_regions) or 1
    total_o = sum(r["count"] for r in otp_regions) or 1
    rows = []
    for m in market_regions:
        mc = m["count"]
        oc = int(otp_by_id.get(m["id"], {}).get("count", 0))
        rows.append({
            "id": m["id"],
            "name": m["name"],
            "market": mc,
            "otp": oc,
            "marketShare": round(mc / total_m * 100, 2),
            "otpShare": round(oc / total_o * 100, 2),
            "penetration": round(oc / mc * 100, 3) if mc else 0.0,
            "affinityIndex": round(m.get("affinityIndex", 0)),
        })
    rows.sort(key=lambda r: r["market"], reverse=True)
    return rows


def _build_workbook(p):
    """Книга из 6 листов по payload дашборда: Сводка, Динамика, Регионы,
    Конкуренты, Прогноз, Сезонность. Пустые секции пропускаются."""
    import datetime as _dt

    from openpyxl import Workbook
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    GREEN, DARK = "52AE30", "20262E"
    wb = Workbook()
    header_fill = PatternFill("solid", fgColor=GREEN)
    header_font = Font(bold=True, color="FFFFFF")
    title_font = Font(bold=True, size=14, color=DARK)
    label_font = Font(bold=True, color=DARK)
    NUM, PCT = "#,##0", "0.000%"

    def style_header(ws, row, ncols):
        for c in range(1, ncols + 1):
            cell = ws.cell(row=row, column=c)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", wrap_text=True)

    def fill_table(ws, headers, rows, widths, num_cols=(), pct_cols=()):
        ws.append(headers)
        style_header(ws, 1, len(headers))
        for r in rows:
            ws.append(r)
        for i, w in enumerate(widths):
            ws.column_dimensions[get_column_letter(i + 1)].width = w
        for row in ws.iter_rows(min_row=2, max_row=1 + len(rows)):
            for cell in row:
                if cell.column in num_cols:
                    cell.number_format = NUM
                elif cell.column in pct_cols:
                    cell.number_format = PCT
        ws.freeze_panes = "A2"

    kpi = p.get("kpi") or {}
    dyn = p.get("dynamics") or {}
    labels = dyn.get("labels") or []
    market = dyn.get("market") or []
    otp = dyn.get("otp") or []

    # --- Лист 1: Сводка (KPI + ключевые выводы) ---
    ws = wb.active
    ws.title = "Сводка"
    ws["A1"] = "Аналитика Wordstat · рынок и бренд ОТП"
    ws["A1"].font = title_font
    ws["A2"] = "Фраза (рынок): %s" % (p.get("phrase") or "")
    ws["A3"] = "Фраза (бренд): %s" % (p.get("otpPhrase") or "")
    ws["A4"] = "Сформировано: %s" % _dt.datetime.now().strftime("%d.%m.%Y %H:%M")
    row = 6
    pairs = [
        ("Диапазон анализа", kpi.get("range")),
        ("Гранулярность", kpi.get("granularity")),
        ("Последний период", kpi.get("periodLabel")),
        ("Количество запросов · рынок", kpi.get("market")),
        ("Количество запросов · ОТП", kpi.get("otp")),
        ("Доля ОТП от рыночных запросов", (kpi.get("share") or 0) / 100.0),
        ("Динамика · рынок", kpi.get("growthMarket")),
        ("Динамика · ОТП", kpi.get("growthOtp")),
        ("Запросы топ-5 банков", kpi.get("bankTotal")),
        ("Прирост запросов банков", kpi.get("bankGrowth")),
        ("SoS · доля голоса ОТП", kpi.get("sos")),
        ("Лидер роста SoS", kpi.get("sosWinner")),
        ("Интенты · доля лидов", kpi.get("intentLeads")),
        ("Интенты · сервисные", kpi.get("intentService")),
        ("Интенты · токсичные", kpi.get("intentToxic")),
        ("Индекс сезонности запросов ОТП", kpi.get("seasonIdx")),
    ]
    for name, value in pairs:
        ws.cell(row=row, column=1, value=name).font = label_font
        cell = ws.cell(row=row, column=2, value=value)
        if name.startswith("Количество"):
            cell.number_format = NUM
        if name.startswith("Доля"):
            cell.number_format = PCT
        row += 1
    ws.column_dimensions["A"].width = 34
    ws.column_dimensions["B"].width = 40

    # --- Лист 2: Динамика (рынок, ОТП, доля) ---
    if labels:
        ws2 = wb.create_sheet("Динамика")
        rows = []
        for i, lab in enumerate(labels):
            m = market[i] if i < len(market) else None
            o = otp[i] if i < len(otp) else None
            share = (o / m) if (m and o is not None) else None
            rows.append([lab, m, o, share])
        fill_table(ws2, ["Период", "Рынок, запросов", "ОТП, запросов", "Доля ОТП"],
                   rows, [16, 16, 15, 12], num_cols=(2, 3), pct_cols=(4,))
        line = LineChart()
        line.title = "Динамика запросов: рынок и ОТП"
        line.height, line.width = 10, 26
        data = Reference(ws2, min_col=2, max_col=3, min_row=1, max_row=1 + len(rows))
        cats = Reference(ws2, min_col=1, min_row=2, max_row=1 + len(rows))
        line.add_data(data, titles_from_data=True)
        line.set_categories(cats)
        ws2.add_chart(line, "F2")

    # --- Лист 3: Регионы (сортировка — по Value Pool, как на дашборде) ---
    regions = p.get("regions") or []
    if regions:
        ws3 = wb.create_sheet("Регионы")
        rows = [[r.get("name"), r.get("market"), r.get("otp"),
                 (r.get("penetration") or 0) / 100.0,
                 r.get("pool"),
                 (r.get("marketShare") or 0) / 100.0,
                 r.get("affinityIndex")] for r in regions]
        fill_table(ws3, ["Регион (субъект РФ)", "Рынок, запросов", "ОТП, запросов",
                         "Доля ОТП от рынка", "Value Pool, запросов",
                         "Доля региона в рынке", "Индекс соответствия"],
                   rows, [38, 16, 15, 17, 19, 19, 18],
                   num_cols=(2, 3, 5), pct_cols=(4, 6))
        n = min(len(regions), 15)
        chart = BarChart()
        chart.type = "bar"
        chart.title = "Топ-15 регионов: рынок и ОТП"
        chart.height, chart.width = 12, 24
        data = Reference(ws3, min_col=2, max_col=3, min_row=1, max_row=1 + n)
        cats = Reference(ws3, min_col=1, min_row=2, max_row=1 + n)
        chart.add_data(data, titles_from_data=True)
        chart.set_categories(cats)
        ws3.add_chart(chart, "H2")

    # --- Лист 4: Конкуренты ---
    comp = p.get("competitors") or []
    if comp and labels:
        ws4 = wb.create_sheet("Конкуренты")
        headers = ["Период"] + [c.get("brand") for c in comp]
        rows = []
        for i, lab in enumerate(labels):
            rows.append([lab] + [(c.get("series") or [None])[i]
                                 if i < len(c.get("series") or []) else None
                                 for c in comp])
        fill_table(ws4, headers, rows, [16] + [14] * len(comp),
                   num_cols=tuple(range(2, len(comp) + 2)))
        line = LineChart()
        line.title = "Брендовые запросы: ОТП и конкуренты"
        line.height, line.width = 10, 26
        data = Reference(ws4, min_col=2, max_col=1 + len(comp),
                         min_row=1, max_row=1 + len(rows))
        cats = Reference(ws4, min_col=1, min_row=2, max_row=1 + len(rows))
        line.add_data(data, titles_from_data=True)
        line.set_categories(cats)
        ws4.add_chart(line, get_column_letter(len(comp) + 3) + "2")

    # --- Лист 5: Прогноз доли ОТП ---
    fc = p.get("forecast") or {}
    if fc.get("labels"):
        ws5 = wb.create_sheet("Прогноз")
        rows = []
        for i, lab in enumerate(fc["labels"]):
            def val(key):
                arr = fc.get(key) or []
                v = arr[i] if i < len(arr) else None
                return (v / 100.0) if v is not None else None
            rows.append([lab, val("actual"), val("base"), val("opt"), val("pess")])
        fill_table(ws5, ["Период", "Факт", "Базовый", "Оптимистичный", "Пессимистичный"],
                   rows, [16, 12, 12, 15, 17], pct_cols=(2, 3, 4, 5))
        line = LineChart()
        line.title = "Прогноз доли ОТП (3 сценария)"
        line.height, line.width = 10, 26
        data = Reference(ws5, min_col=2, max_col=5, min_row=1, max_row=1 + len(rows))
        cats = Reference(ws5, min_col=1, min_row=2, max_row=1 + len(rows))
        line.add_data(data, titles_from_data=True)
        line.set_categories(cats)
        ws5.add_chart(line, "H2")

    # --- Лист 6: Интенты (структура брендовых запросов ОТП) ---
    intents = p.get("intents") or {}
    if intents.get("labels"):
        ws_i = wb.create_sheet("Интенты")
        rows = []
        for i, lab in enumerate(intents["labels"]):
            r = (intents.get("rows") or [[]])[i] if i < len(intents.get("rows") or []) else []
            vals = [r[j] if j < len(r) else None for j in range(4)]
            tot = sum(v for v in vals if v) or 1
            rows.append([lab] + vals + [v / tot if v is not None else None for v in vals])
        fill_table(ws_i, ["Месяц", "Продуктовый (лиды)", "Сервисный", "Токсичный", "Прочее",
                          "Лиды, %", "Сервис, %", "Токсичные, %", "Прочее, %"],
                   rows, [14, 17, 13, 13, 12, 11, 12, 13, 11],
                   num_cols=(2, 3, 4, 5), pct_cols=(6, 7, 8, 9))

    # --- Лист 7: Сезонность (матрицы год × месяц) ---
    sea = p.get("seasonality") or {}
    if sea.get("years"):
        ws6 = wb.create_sheet("Сезонность")
        months = sea.get("months") or []
        for block, key in (("Рынок: запросы по месяцам", "market"),
                           ("ОТП: запросы по месяцам", "otp")):
            ws6.append([block])
            ws6.cell(row=ws6.max_row, column=1).font = title_font
            ws6.append(["Год"] + months)
            style_header(ws6, ws6.max_row, len(months) + 1)
            for yi, year in enumerate(sea["years"]):
                vals = (sea.get(key) or [[]])[yi] if yi < len(sea.get(key) or []) else []
                ws6.append([year] + [vals[i] if i < len(vals) else None
                                     for i in range(len(months))])
                for cell in ws6[ws6.max_row][1:]:
                    cell.number_format = NUM
            ws6.append([])
        ws6.column_dimensions["A"].width = 10
        for i in range(len(months)):
            ws6.column_dimensions[get_column_letter(i + 2)].width = 11

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer


def _build_compare_workbook(labels, series):
    """Книга сравнения фраз: лист «Сравнение» (период × фразы) + итоги + график."""
    from openpyxl import Workbook
    from openpyxl.chart import LineChart, Reference
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Сравнение"
    headers = ["Период"] + [s.get("phrase") or "" for s in series]
    ws.append(headers)
    fill = PatternFill("solid", fgColor="52AE30")
    hfont = Font(bold=True, color="FFFFFF")
    for c in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c)
        cell.fill, cell.font = fill, hfont
        cell.alignment = Alignment(horizontal="center", wrap_text=True)

    for i, lab in enumerate(labels):
        row = [lab]
        for s in series:
            m = s.get("monthly") or []
            row.append(m[i] if i < len(m) else None)
        ws.append(row)

    data_last = ws.max_row
    ws.append(["Итого"] + [s.get("total") for s in series])
    for c in range(1, len(headers) + 1):
        ws.cell(row=ws.max_row, column=c).font = Font(bold=True)

    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, min_col=2):
        for cell in row:
            cell.number_format = "#,##0"
    ws.column_dimensions["A"].width = 14
    for i in range(len(series)):
        ws.column_dimensions[get_column_letter(i + 2)].width = 18
    ws.freeze_panes = "B2"

    if series and labels:
        chart = LineChart()
        chart.title = "Сравнение запросов по фразам"
        chart.height, chart.width = 11, 26
        data = Reference(ws, min_col=2, max_col=1 + len(series),
                         min_row=1, max_row=data_last)
        cats = Reference(ws, min_col=1, min_row=2, max_row=data_last)
        chart.add_data(data, titles_from_data=True)
        chart.set_categories(cats)
        ws.add_chart(chart, get_column_letter(len(series) + 3) + "2")

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer


def _safe_int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _safe_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _safe_name(phrase):
    keep = [c if c.isalnum() else "_" for c in phrase.lower()]
    return ("".join(keep)[:40]) or "export"


def _resolve_port():
    """Порт: --port N → переменная PORT → 5000 по умолчанию.

    На macOS порт 5000 по умолчанию занимает AirPlay (IPv6 ::1), поэтому
    возможность переопределить порт особенно полезна локально.
    """
    argv = sys.argv
    if "--port" in argv:
        try:
            return int(argv[argv.index("--port") + 1])
        except (IndexError, ValueError):
            pass
    return int(os.environ.get("PORT", "5000"))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=_resolve_port(), debug=False)
