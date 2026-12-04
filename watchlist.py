"""
Персистентен watchlist от до config.WATCHLIST_SIZE тикера.

Логика (отговаря на изискването "5 акции, не различни всеки път"):
  - Всеки scan цикъл прескорираме и текущите watchlist тикери, и нови кандидати.
  - Тикер СЛИЗА от списъка само ако score-ът му падне под EXIT_THRESHOLD.
  - Свободните места (до WATCHLIST_SIZE) се пълнят с най-добре score-ваните
    нови кандидати.
  - Нищо не се разбърква на случаен принцип - затова получаваш "същата
    акция пак по-късно", а не нови 5 всеки път.
"""
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone

import requests

import config
from scoring import ScoreResult

log = logging.getLogger("watchlist")

# Ключ в Upstash Redis, под който пазим целия watchlist като един JSON blob.
_UPSTASH_KEY = "pennystockscanner:watchlist"

# (05.11, виж try_claim_alert_slot по-долу) Fallback само ако Upstash не е
# конфигуриран - пази "кой тикер вече пратихме алърт за" В РАМКИТЕ на този
# процес. Нулира се при restart, но тогава Upstash fallback-ът на локалния
# файл за watchlist-а е активен и изобщо.
_local_alert_claims: dict = {}
_local_alert_lock = threading.Lock()


def _upstash_configured() -> bool:
    return bool(config.UPSTASH_REDIS_REST_URL and config.UPSTASH_REDIS_REST_TOKEN)


def _upstash_cmd(*args):
    """Едно REST повикване към Upstash Redis (https://upstash.com/docs/redis/features/restapi) -
    POST към базовия URL с JSON масив-команда, напр. ["GET","key"] / ["SET","key","value"],
    връща стойността на "result" от отговора."""
    resp = requests.post(
        config.UPSTASH_REDIS_REST_URL,
        headers={"Authorization": f"Bearer {config.UPSTASH_REDIS_REST_TOKEN}"},
        json=list(args),
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json().get("result")


def _ensure_data_dir():
    os.makedirs(config.DATA_DIR, exist_ok=True)


def load_watchlist() -> dict:
    """ВАЖНО (18.09, по оплакване на потребителя за повторни ВИСОК ПОТЕНЦИАЛ
    email-и след всеки push/redeploy на Render): безплатният Render план НЕ
    пази локалния диск между deploy-ите - watchlist.json (кой тикер вече е
    алъртнат) се изтриваше при всеки нов push, което караше вече-алъртнати
    тикери (напр. GSUN, TEAD) да изглеждат "нови" пак и да пращат втори
    email щом score-ът им отново се потвърдеше.

    Ако UPSTASH_REDIS_REST_URL/UPSTASH_REDIS_REST_TOKEN са зададени
    (безплатен Upstash Redis акаунт - виж README/.env.example), пазим
    watchlist-а ТАМ вместо на локалния Render диск - Upstash е външен на
    Render контейнера, значи паметта оцелява през ВСЕКИ redeploy/restart.
    Ако не са зададени, продължаваме по старому с локалния файл (работи си
    нормално, просто паметта не оцелява redeploy - старото поведение)."""
    if _upstash_configured():
        try:
            raw = _upstash_cmd("GET", _UPSTASH_KEY)
            return json.loads(raw) if raw else {}
        except Exception as e:
            log.error("Upstash GET се провали (%s) - тръгвам с празен watchlist тази обиколка.", e)
            return {}
    _ensure_data_dir()
    if not os.path.exists(config.WATCHLIST_FILE):
        return {}
    try:
        with open(config.WATCHLIST_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def save_watchlist(watchlist: dict):
    if _upstash_configured():
        try:
            _upstash_cmd("SET", _UPSTASH_KEY, json.dumps(watchlist, ensure_ascii=False))
            return
        except Exception as e:
            log.error("Upstash SET се провали (%s) - watchlist промените НЕ са запазени тази обиколка.", e)
            return
    _ensure_data_dir()
    with open(config.WATCHLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(watchlist, f, indent=2, ensure_ascii=False)


def try_claim_alert_slot(symbol: str, ttl_seconds: int) -> bool:
    """Атомна защита (05.11, по реално оплакване на потребителя: "по 2
    имейла от една и съща стратегия по едно и също време за един и същи
    тикер"). Прочетено внимателно целия main.py/notifier.py/watchlist.py -
    единствения начин това да се случи при коректно еднонишково изпълнение
    е: (а) Render service-ът реално има повече от 1 инстанция (Render
    dashboard -> Settings -> Scaling за ТОЗИ бот - проверка препоръчана на
    потребителя), две напълно отделни Python процеса, всеки със собствена
    фонова нишка, ИЛИ (б) Upstash SET се провали тихо точно след успешен
    email (виж save_watchlist по-горе - лог "промените НЕ са запазени"),
    следващият цикъл преизчислява от старото (все още "не алъртнат")
    състояние и праща пак.

    И в двата случая проблемът е, че "прочети watchlist -> провери
    alerted_high_potential -> прати email -> запиши watchlist" НЕ е атомна
    операция - между прочитането и записването друг процес/цикъл може да
    направи същото. SET key value NX ("само ако липсва") на Upstash обаче
    Е атомна операция НА СЪРВЪРА - затова е отделен, самостоятелен "заявка
    за право да алъртна точно този тикер точно сега" ключ, независим от
    целия watchlist blob. Ако резултатът е None - друг процес/цикъл вече е
    "заявил" (и съответно пратил) алърт за този тикер в последните
    ttl_seconds секунди - връщаме False и _maybe_alert_high_potential
    пропуска email-а.

    Fail-open при Upstash грешка тук (връщаме True) - по-добре рядък
    дублиран email, отколкото изпуснат истински нов сигнал заради временен
    проблем с Upstash. Ако Upstash не е конфигуриран изобщо, пазим локален
    process-only lock - помага само срещу дублиране В РАМКИТЕ на същия
    процес (две отделни Render инстанции без Upstash нямат начин да се
    "видят" една друга - затова Upstash силно се препоръчва, а потребителят
    вече го има зададен)."""
    if _upstash_configured():
        try:
            key = f"{_UPSTASH_KEY}:alert_claim:{symbol}"
            result = _upstash_cmd("SET", key, "1", "NX", "EX", str(ttl_seconds))
            return result == "OK"
        except Exception as e:
            log.error(
                "Upstash SET NX (alert claim) се провали за %s (%s) - пускам алърта (fail-open).",
                symbol, e,
            )
            return True
    with _local_alert_lock:
        now = time.time()
        last = _local_alert_claims.get(symbol)
        if last is not None and (now - last) < ttl_seconds:
            return False
        _local_alert_claims[symbol] = now
        return True


def release_alert_slot(symbol: str):
    """Освобождава claim-а от try_claim_alert_slot ПРЕДИ изтичането на
    ttl_seconds (05.11) - вика се САМО когато send_alert() върне False
    заради anti-spam темпото (MIN_EMAIL_INTERVAL_SECONDS/MAX_EMAILS_PER_DAY,
    виж notifier.py) - т.е. email-ът РЕАЛНО не е пратен. Без това, claim-ът
    би блокирал следващия легитимен опит за този тикер до 30 мин (config.
    ALERT_DEDUP_LOCK_SECONDS), дори email-ът никога да не е излетял - same
    клас бъг като стария alerted_high_potential проблем от 18.09 (виж
    _maybe_alert_high_potential), просто на ново място. Best-effort - грешка
    тук само се логва, не спира нищо (claim-ът просто ще изтече сам след
    ttl_seconds, както обикновено)."""
    if _upstash_configured():
        try:
            key = f"{_UPSTASH_KEY}:alert_claim:{symbol}"
            _upstash_cmd("DEL", key)
        except Exception as e:
            log.error("Upstash DEL (release alert claim) се провали за %s (%s) - ще изтече сам след ttl.", symbol, e)
        return
    with _local_alert_lock:
        _local_alert_claims.pop(symbol, None)


def update_watchlist(current: dict, all_scores: list[ScoreResult]) -> tuple[dict, list, list]:
    """
    current: {symbol: {...meta}} - текущия персистиран watchlist
    all_scores: ScoreResult за ВСИЧКИ разгледани тикери тази обиколка
                (трябва да включва и вече присъстващите в current)

    Връща (нов_watchlist, добавени_symbols, свалени_symbols)
    """
    scores_by_symbol = {s.symbol: s for s in all_scores}
    now = datetime.now(timezone.utc).isoformat()

    kept = {}
    dropped = []
    for symbol, meta in current.items():
        result = scores_by_symbol.get(symbol)
        if result is None:
            # ВАЖНО (18.09, намерено при цялостен преглед на кода): result е
            # None когато тикерът просто НЕ Е бил score-нат тази обиколка
            # (напр. временна грешка при взимане на bars/новини - виж
            # _score_symbols в main.py, което просто логва WARNING и
            # прескача символа) - това НЕ Е същото като "score-ът реално падна
            # под EXIT_THRESHOLD". Преди тук липсата на резултат директно
            # водеше до "else: dropped.append(symbol)" - т.е. една временна
            # грешка на API-то изхвърляше тикера от watchlist-а и БЪРШЕШЕ
            # meta["alerted_high_potential"] му (виж _maybe_alert_high_
            # potential/watchlist.py::update_watchlist по-горе), карайки
            # следващото истинско влизане да изглежда "ново" и да прати
            # дублиран email. Сега пазим тикера непокътнат и просто пробваме
            # пак следващия цикъл с пресни данни.
            kept[symbol] = meta
        elif result.should_stay_in_watchlist:
            meta["last_score"] = result.score
            meta["last_checked"] = now
            kept[symbol] = meta
        else:
            dropped.append(symbol)

    free_slots = config.WATCHLIST_SIZE - len(kept)
    added = []
    if free_slots > 0:
        candidates = [
            s for s in all_scores
            if s.symbol not in kept and s.should_stay_in_watchlist
        ]
        candidates.sort(key=lambda s: s.score, reverse=True)
        for result in candidates[:free_slots]:
            kept[result.symbol] = {
                "added_at": now,
                "last_score": result.score,
                "last_checked": now,
            }
            added.append(result.symbol)

    return kept, added, dropped
