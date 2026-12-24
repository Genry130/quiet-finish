import json
import os
import time
from datetime import datetime
import requests

# ================= НАСТРОЙКИ =================
TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")
STATE_FILE = "quiet_finish_state.json"

# Фильтры стратегии («Стук в дверь» / мягкий порог 0.25 или 0.40)
MIN_MINUTE = 15
MAX_MINUTE = 35
MIN_SHOTS_ON_TARGET = 1
MIN_TOTAL_SHOTS = 3
MIN_ACTIVITY_INDEX = 0.25  # Можете поменять на 0.40

# Настройки цикла (если запускается через workflow_dispatch на несколько часов)
RUN_IN_LOOP = True         # True — крутится сам в цикле; False — один проход (для cron)
LOOP_INTERVAL_SEC = 90     # Пауза между проверками (в секундах)
MAX_RUNTIME_SEC = 5.5 * 3600  # Остановка через 5.5 часов, чтобы GitHub Actions успел сделать git push

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}


# ================= РАБОТА С БАЗОЙ СОСТОЯНИЯ =================
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and "matches" in data:
                    return data
        except Exception as e:
            print(f"Ошибка чтения {STATE_FILE}: {e}")
    return {"matches": {}, "stats": {"wins": 0, "losses": 0}}


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Ошибка сохранения {STATE_FILE}: {e}")


def get_stats_string(state):
    wins = state["stats"].get("wins", 0)
    losses = state["stats"].get("losses", 0)
    total = wins + losses
    if total == 0:
        return "0✅ / 0❌"
    win_rate = round((wins / total) * 100, 1)
    return f"{wins}✅ / {losses}❌ ({win_rate}%)"


# ================= TELEGRAM =================
def send_telegram(text):
    if not TG_TOKEN or not TG_CHAT_ID:
        print("Не заданы TG_TOKEN или TG_CHAT_ID!")
        return False
    url = f"https://telegram.org{TG_TOKEN}/sendMessage"
    payload = {
        "chat_id": TG_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = requests.post(url, json=payload, timeout=15)
        return resp.status_code == 200
    except Exception as e:
        print(f"Ошибка отправки в Telegram: {e}")
        return False


# ================= 365SCORES API =================
def fetch_365_live():
    url = "https://365scores.com"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        print(f"Ошибка запроса live-матчей 365Scores: {e}")
    return {}


def fetch_365_stats(game_id):
    url = f"https://365scores.com{game_id}"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        print(f"Ошибка статистики матча {game_id}: {e}")
    return {}


def fetch_365_game_details(game_id):
    url = f"https://365scores.com{game_id}"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return {}


def parse_365_statistics(stats_json):
    """Извлекает удары в створ, всего ударов, угловые и красные карточки."""
    sot = 0
    total_shots = 0
    corners = 0
    red_cards = 0

    games = stats_json.get("games", [])
    if not games:
        return sot, total_shots, corners, red_cards

    statistics = games[0].get("statistics", [])
    for stat in statistics:
        name = stat.get("name", "").lower()
        vals = stat.get("vals", [])
        if len(vals) < 2:
            continue
        try:
            v1 = int(str(vals[0]).replace("%", "").strip() or 0)
            v2 = int(str(vals[1]).replace("%", "").strip() or 0)
            total_val = v1 + v2
        except ValueError:
            continue

        if "shots on target" in name or "в створ" in name:
            sot = total_val
        elif name in ("total shots", "shots", "всего ударов", "удары"):
            total_shots = total_val
        elif "corner" in name or "угловые" in name:
            corners = total_val
        elif "red card" in name or "красные" in name:
            red_cards = total_val

    return sot, total_shots, corners, red_cards


def calculate_activity_index(minute, sot, total_shots, corners):
    if minute <= 0:
        return 0.0
    # Взвешенная активность на минуту игрового времени
    weighted_events = (sot * 2.5) + (total_shots * 1.0) + (corners * 0.7)
    return round(weighted_events / minute, 2)


# ================= ПРОВЕРКА РЕЗУЛЬТАТОВ (✅ / ❌) =================
def update_results(state):
    updated = False
    for match_key, info in list(state["matches"].items()):
        if info.get("status") != "pending":
            continue

        game_id = info.get("game_id")
        if not game_id:
            continue

        details = fetch_365_game_details(game_id)
        game = details.get("game", {})
        if not game:
            continue

        status_group = game.get("statusGroup")  # 4 = матч завершён
        home_score = game.get("homeCompetitor", {}).get("score", 0)
        away_score = game.get("awayCompetitor", {}).get("score", 0)

        # Если гол уже забит (ТБ 0.5 зашёл досрочно) или матч закончился
        if (home_score + away_score) >= 1:
            info["status"] = "win"
            info["final_score"] = f"{home_score}:{away_score}"
            state["stats"]["wins"] += 1
            updated = True
            print(f"[WIN] {info['match_name']} ({home_score}:{away_score})")
        elif status_group == 4:
            info["status"] = "loss"
            info["final_score"] = f"{home_score}:{away_score}"
            state["stats"]["losses"] += 1
            updated = True
            print(f"[LOSS] {info['match_name']} ({home_score}:{away_score})")

    if updated:
        save_state(state)


# ================= ОСНОВНОЙ ПРОХОД СКАНЕРА =================
def scan_once(state):
    live_data = fetch_365_live()
    games = live_data.get("games", [])
    countries = {c["id"]: c["name"] for c in live_data.get("countries", [])}
    competitions = {c["id"]: c for c in live_data.get("competitions", [])}

    print(f"[{datetime.now().strftime('%H:%M:%S')}] Найдено live-матчей: {len(games)}")

    for g in games:
        game_id = str(g.get("id"))
        match_key = f"365_{game_id}"

        # ЖЁСТКАЯ ЗАЩИТА ОТ ДУБЛЕЙ
        if match_key in state["matches"]:
            continue

        # Проверка статуса (идёт игра) и минуты
        status_group = g.get("statusGroup")
        if status_group != 3:  # 3 = In Progress
            continue

        minute = int(g.get("gameTime", 0) or 0)
        if not (MIN_MINUTE <= minute <= MAX_MINUTE):
            continue

        # Проверка счёта (строго 0:0)
        home_comp = g.get("homeCompetitor", {})
        away_comp = g.get("awayCompetitor", {})
        home_score = int(home_comp.get("score", 0) or 0)
        away_score = int(away_comp.get("score", 0) or 0)
        if home_score != 0 or away_score != 0:
            continue

        # Запрос детальной статистики матча
        stats_json = fetch_365_stats(game_id)
        sot, total_shots, corners, red_cards = parse_365_statistics(stats_json)

        if red_cards > 0:
            continue
        if sot < MIN_SHOTS_ON_TARGET or total_shots < MIN_TOTAL_SHOTS:
            continue

        activity_idx = calculate_activity_index(minute, sot, total_shots, corners)
        if activity_idx < MIN_ACTIVITY_INDEX:
            continue

        # Формируем название страны, турнира и команд
        comp_id = g.get("competitionId")
        comp_info = competitions.get(comp_id, {})
        country_name = countries.get(comp_info.get("countryId"), "World")
        league_name = comp_info.get("name", "Tournament")
        match_name = f"{home_comp.get('name', 'Home')} - {away_comp.get('name', 'Away')}"

        stats_line = get_stats_string(state)

        msg = (
            f"🚪 <b>Стук в дверь — ТБ 0.5 в матче (0:0)</b>\n"
            f"🏆 {country_name} — {league_name}\n"
            f"🔥 {match_name}\n"
            f"⏱ Минута: <b>{minute}'</b>\n"
            f"🎯 В створ: <b>{sot}</b> | Всего ударов: <b>{total_shots}</b>\n"
            f"🚩 Угловые: <b>{corners}</b> | ⚡ Индекс: <b>{activity_idx}</b>\n"
            f"📈 Статистика: {stats_line}"
        )

        if send_telegram(msg):
            # Сразу фиксируем в памяти и сохраняем на диск
            state["matches"][match_key] = {
                "game_id": game_id,
                "match_name": match_name,
                "league": f"{country_name} — {league_name}",
                "minute": minute,
                "index": activity_idx,
                "status": "pending",
                "sent_at": datetime.now().isoformat(),
            }
            save_state(state)
            print(f"[SENT] {match_name} ({minute}') | Индекс: {activity_idx}")


def main():
    state = load_state()
    start_time = time.time()

    while True:
        try:
            update_results(state)
            scan_once(state)
        except Exception as e:
            print(f"Непредвиденная ошибка в цикле: {e}")

        if not RUN_IN_LOOP:
            break

        if time.time() - start_time >= MAX_RUNTIME_SEC:
            print("Достигнут лимит времени сессии GitHub Actions. Завершение для сохранения состояния.")
            break

        time.sleep(LOOP_INTERVAL_SEC)


if __name__ == "__main__":
    main()
