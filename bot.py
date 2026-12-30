import os
import json
import datetime
import requests
from concurrent.futures import ThreadPoolExecutor

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")

# Фильтры "Стук в дверь" (ТБ 0.5 в матче при 0:0)
MIN_MINUTE = 60
MAX_MINUTE = 75
MIN_SHOTS_ON_TARGET = 3       # Выстрелы в цель
MIN_TOTAL_SHOTS = 12           # Минимум ударов всего
MIN_ACTIVITY_INDEX = 0.40     # Порог индекса активности

STATE_FILE = "sent_matches.json"

ESPN_HOST = "".join(["site.api.", "espn", ".com"])
S365_HOST = "".join(["webws.", "365scores", ".com"])
TG_HOST = "".join(["api.", "telegram", ".org"])

S365_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://365scores.com",
    "Origin": "https://365scores.com",
}

LEAGUES = [
    "all",
    "eng.1", "eng.2", "eng.3", "eng.4",
    "esp.1", "esp.2",
    "ita.1", "ita.2",
    "ger.1", "ger.2",
    "fra.1", "fra.2",
    "ned.1", "ned.2",
    "por.1", "bel.1", "tur.1", "sco.1", "sui.1", "aut.1", "gre.1", "den.1", "swe.1", "nor.1", "pol.1", "cze.1", "rou.1",
    "uefa.champions", "uefa.europa", "uefa.europa.conf",
    "bra.1", "arg.1", "mex.1", "usa.1", "col.1", "chi.1",
    "jpn.1", "kor.1", "aus.1", "sau.1", "chn.1", "ind.1", "idn.1",
    "fifa.friendly", "fifa.worldq.uefa", "fifa.worldq.conmebol"
]

STOP_WORDS = {"fc", "cf", "sc", "ac", "afc", "united", "city", "town", "rovers", "athletic", "club", "sport", "real", "deportivo"}

def load_state():
    default_state = {"matches": {}, "wins": 0, "losses": 0}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    data.setdefault("matches", {})
                    data.setdefault("wins", 0)
                    data.setdefault("losses", 0)
                    return data
        except Exception:
            pass
    return default_state

def save_state(state):
    matches = state.get("matches", {})
    if len(matches) > 500:
        last_keys = list(matches.keys())[-500:]
        state["matches"] = {k: matches[k] for k in last_keys}
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

def send_telegram(text):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    try:
        url = f"https://{TG_HOST}/bot{TG_TOKEN}/sendMessage"
        requests.post(
            url,
            json={"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=10,
        )
    except Exception as e:
        print("Ошибка Telegram:", e)

def extract_tokens(title):
    clean = "".join(ch if ch.isalnum() or ch.isspace() else " " for ch in title.lower())
    return {w for w in clean.split() if len(w) > 3 and w not in STOP_WORDS}

def is_duplicate_match(title, seen_titles, seen_token_sets):
    t_low = title.lower()
    if t_low in seen_titles:
        return True
    tokens = extract_tokens(title)
    if not tokens:
        return False
    for existing in seen_token_sets:
        if len(tokens & existing) >= 1 and len(tokens) <= 4 and len(existing) <= 4:
            if len(tokens & existing) >= min(2, len(tokens), len(existing)):
                return True
        if len(tokens & existing) >= 2:
            return True
    return False

def get_stat_val(competitor, stat_names):
    for s in competitor.get("statistics", []):
        if isinstance(s, dict) and s.get("name") in stat_names:
            try:
                return int(float(s.get("displayValue", 0)))
            except Exception:
                return 0
    return 0

def american_to_decimal(am_odd):
    try:
        val = float(am_odd)
        if val > 0:
            return round(1 + val / 100, 2)
        elif val < 0:
            return round(1 + 100 / abs(val), 2)
    except Exception:
        pass
    return None

def parse_prematch_odds(comp):
    try:
        odds_list = comp.get("odds") or []
        if not odds_list or not isinstance(odds_list, list):
            return ""
        od = odds_list[0]
        total_line = od.get("overUnder")
        ml = od.get("moneyline") or {}
        h_dec = american_to_decimal((ml.get("home") or {}).get("close", {}).get("odds"))
        d_dec = american_to_decimal((ml.get("draw") or {}).get("close", {}).get("odds"))
        a_dec = american_to_decimal((ml.get("away") or {}).get("close", {}).get("odds"))
        parts = []
        if total_line:
            parts.append(f"Тотал линии: <b>{total_line}</b>")
        if h_dec and d_dec and a_dec:
            parts.append(f"Кэфы (П1/Х/П2): <b>{h_dec} / {d_dec} / {a_dec}</b>")
        return "\n📊 " + " | ".join(parts) if parts else ""
    except Exception:
        return ""

def format_stats_line(state):
    wins = state.get("wins", 0)
    losses = state.get("losses", 0)
    total = wins + losses
    if total == 0:
        return "\n📈 Статистика: <b>0✅ / 0❌</b>"
    winrate = round((wins / total) * 100, 1)
    return f"\n📈 Статистика: <b>{wins}✅ / {losses}❌ ({winrate}%)</b>"

def fetch_espn_events():
    events_by_id = {}
    today_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")

    def get_league(league):
        try:
            url = f"https://{ESPN_HOST}/apis/site/v2/sports/soccer/{league}/scoreboard?dates={today_str}"
            res = requests.get(url, timeout=8)
            if res.status_code == 200:
                data = res.json()
                leagues_info = data.get("leagues") or []
                l_name = leagues_info[0].get("name") if leagues_info and isinstance(leagues_info[0], dict) else ""
                evs = data.get("events") or []
                for ev in evs:
                    if isinstance(ev, dict):
                        ev["_espn_league"] = l_name or (ev.get("season") or {}).get("slug") or "Футбол"
                return evs
        except Exception:
            pass
        return []

    with ThreadPoolExecutor(max_workers=20) as executor:
        for ev_list in executor.map(get_league, LEAGUES):
            for ev in ev_list:
                if isinstance(ev, dict) and ev.get("id"):
                    events_by_id[str(ev.get("id"))] = ev

    return events_by_id
def fetch_365scores_live():
    try:
        url = f"https://{S365_HOST}/web/games/allscores/?appTypeId=5&langId=1&timezoneName=UTC&userCountryId=1&sports=1&onlyLiveGames=true"
        res = requests.get(url, headers=S365_HEADERS, timeout=10)
        if res.status_code == 200:
            data = res.json()
            countries = {c.get("id"): c.get("name", "") for c in (data.get("countries") or []) if isinstance(c, dict)}
            competitions = {}
            for c in (data.get("competitions") or []):
                if isinstance(c, dict):
                    c_name = c.get("name", "")
                    country = countries.get(c.get("countryId"), "")
                    competitions[c.get("id")] = f"{country} — {c_name}" if country else c_name

            games = data.get("games") or []
            for g in games:
                if isinstance(g, dict):
                    g["_comp_name"] = competitions.get(g.get("competitionId"), "365Scores Live")
            return games
    except Exception as e:
        print("Ошибка 365Scores live:", e)
    return []

def get_365_game_details(game_id):
    try:
        url = f"https://{S365_HOST}/web/game/?appTypeId=5&langId=1&timezoneName=UTC&userCountryId=1&gameId={game_id}"
        res = requests.get(url, headers=S365_HEADERS, timeout=8)
        if res.status_code == 200:
            return res.json().get("game")
    except Exception:
        pass
    return None

def get_365_stats(game_id):
    total_shots, shots_on, corners, red_cards = 0, 0, 0, 0
    try:
        url = f"https://{S365_HOST}/web/game/stats/?appTypeId=5&langId=1&timezoneName=UTC&userCountryId=1&games={game_id}"
        res = requests.get(url, headers=S365_HEADERS, timeout=8)
        if res.status_code != 200:
            return None
        stats = res.json().get("statistics") or []
        for st in stats:
            if not isinstance(st, dict):
                continue
            name = str(st.get("name") or "").lower()
            try:
                val = int(float(str(st.get("value") or 0).replace("%", "")))
            except Exception:
                val = 0

            if name in ("total shots", "shots total"):
                total_shots += val
            elif name in ("shots on target", "shots on goal"):
                shots_on += val
            elif name in ("corners", "corner kicks"):
                corners += val
            elif name == "red cards":
                red_cards += val
        return total_shots, shots_on, corners, red_cards
    except Exception:
        return None

def main():
    state_data = load_state()
    matches_db = state_data["matches"]

    espn_events = fetch_espn_events()
    s365_events = fetch_365scores_live()
    s365_by_id = {f"s365_{g.get('id')}": g for g in s365_events if isinstance(g, dict) and g.get("id")}

    updated = False

    # 1. Проверяем завершение матчей (ESPN + 365Scores)
    for mid, info in list(matches_db.items()):
        if not isinstance(info, dict) or info.get("status") != "pending":
            continue

        if mid.startswith("s365_"):
            g_obj = s365_by_id.get(mid)
            if not g_obj:
                raw_id = mid.replace("s365_", "")
                g_obj = get_365_game_details(raw_id)
            if not g_obj:
                continue

            h_sc = int((g_obj.get("homeCompetitor") or {}).get("score") or 0)
            a_sc = int((g_obj.get("awayCompetitor") or {}).get("score") or 0)
            st_group = g_obj.get("statusGroup")

            if (h_sc + a_sc) > 0:
                info["status"] = "win"
                state_data["wins"] += 1
                updated = True
            elif st_group == 4:
                info["status"] = "loss"
                state_data["losses"] += 1
                updated = True
        else:
            ev = espn_events.get(mid)
            if not ev:
                continue
            status = ev.get("status") or {}
            game_state = (status.get("type") or {}).get("state")
            comp = (ev.get("competitions") or [{}])[0]
            competitors = comp.get("competitors") or []
            if len(competitors) < 2:
                continue
            home = competitors[0] if competitors[0].get("homeAway") == "home" else competitors[1]
            away = competitors[1] if competitors[0].get("homeAway") == "home" else competitors[0]
            current_goals = int(home.get("score") or 0) + int(away.get("score") or 0)

            if current_goals > 0:
                info["status"] = "win"
                state_data["wins"] += 1
                updated = True
            elif game_state == "post":
                info["status"] = "loss"
                state_data["losses"] += 1
                updated = True

    seen_titles = {(v.get("match") or "").lower() for v in matches_db.values() if isinstance(v, dict)}
    seen_token_sets = [extract_tokens(v.get("match") or "") for v in matches_db.values() if isinstance(v, dict)]

    # 2. Сканируем ESPN
    for event_id, ev in espn_events.items():
        if event_id in matches_db:
            continue
        status = ev.get("status") or {}
        if (status.get("type") or {}).get("state") != "in":
            continue
        elapsed = int(status.get("clock", 0)) // 60
        if not (MIN_MINUTE <= elapsed <= MAX_MINUTE):
            continue

        comp = (ev.get("competitions") or [{}])[0]
        competitors = comp.get("competitors") or []
        if len(competitors) < 2:
            continue
        home = competitors[0] if competitors[0].get("homeAway") == "home" else competitors[1]
        away = competitors[1] if competitors[0].get("homeAway") == "home" else competitors[0]

        if int(home.get("score") or 0) != 0 or int(away.get("score") or 0) != 0:
            continue

        home_name = (home.get("team") or {}).get("shortDisplayName") or "Home"
        away_name = (away.get("team") or {}).get("shortDisplayName") or "Away"
        match_title = f"{home_name} - {away_name}"
        if is_duplicate_match(match_title, seen_titles, seen_token_sets):
            continue

        shots_on_target = get_stat_val(home, ["shotsOnTarget"]) + get_stat_val(away, ["shotsOnTarget"])
        total_shots = get_stat_val(home, ["totalShots"]) + get_stat_val(away, ["totalShots"])
        corners = get_stat_val(home, ["wonCorners"]) + get_stat_val(away, ["wonCorners"])
        red_cards = get_stat_val(home, ["redCards"]) + get_stat_val(away, ["redCards"])

        if red_cards != 0:
            continue

        activity_index = round((total_shots + shots_on_target * 2 + corners * 0.5) / max(elapsed, 1), 2)
        if shots_on_target >= MIN_SHOTS_ON_TARGET and total_shots >= MIN_TOTAL_SHOTS and activity_index >= MIN_ACTIVITY_INDEX:
            league_name = ev.get("_espn_league") or "Футбол"
            matches_db[event_id] = {"status": "pending", "match": match_title}
            seen_titles.add(match_title.lower())
            seen_token_sets.append(extract_tokens(match_title))
            updated = True

            msg = (
                f"🚪 <b>Стук в дверь — ТБ 0.5 в матче (0:0)</b>\n"
                f"🏆 {league_name}\n"
                f"🔥 <b>{match_title}</b>\n"
                f"⏱ Минута: <b>{elapsed}'</b>\n"
                f"🎯 В створ: <b>{shots_on_target}</b> | Всего ударов: <b>{total_shots}</b>\n"
                f"🚩 Угловые: <b>{corners}</b> | ⚡ Индекс: <b>{activity_index}</b>"
                f"{parse_prematch_odds(comp)}"
                f"{format_stats_line(state_data)}"
            )
            send_telegram(msg)

    # 3. Сканируем 365Scores (живые матчи имеют statusGroup == 3)
    for g in s365_events:
        raw_id = g.get("id")
        if not raw_id:
            continue
        s365_id = f"s365_{raw_id}"
        if s365_id in matches_db:
            continue

        if g.get("statusGroup") != 3:
            continue

        if not g.get("hasStats"):
            continue

        elapsed = int(g.get("gameTime") or 0)
        if not (MIN_MINUTE <= elapsed <= MAX_MINUTE):
            continue

        home_comp = g.get("homeCompetitor") or {}
        away_comp = g.get("awayCompetitor") or {}

        if int(home_comp.get("score") or 0) != 0 or int(away_comp.get("score") or 0) != 0:
            continue

        home_name = home_comp.get("name") or "Home"
        away_name = away_comp.get("name") or "Away"
        match_title = f"{home_name} - {away_name}"
        if is_duplicate_match(match_title, seen_titles, seen_token_sets):
            continue

        stats = get_365_stats(raw_id)
        if not stats:
            continue

        total_shots, shots_on_target, corners, red_cards = stats
        if red_cards != 0:
            continue

        if shots_on_target < MIN_SHOTS_ON_TARGET or total_shots < MIN_TOTAL_SHOTS:
            continue

        activity_index = round((total_shots + shots_on_target * 2 + corners * 0.5) / max(elapsed, 1), 2)
        if activity_index >= MIN_ACTIVITY_INDEX:
            league_name = g.get("_comp_name") or "365Scores"
            matches_db[s365_id] = {"status": "pending", "match": match_title}
            seen_titles.add(match_title.lower())
            seen_token_sets.append(extract_tokens(match_title))
            updated = True

            msg = (
                f"🚪 <b>Стук в дверь — ТБ 0.5 в матче (0:0)</b>\n"
                f"🏆 {league_name}\n"
                f"🔥 <b>{match_title}</b>\n"
                f"⏱ Минута: <b>{elapsed}'</b>\n"
                f"🎯 В створ: <b>{shots_on_target}</b> | Всего ударов: <b>{total_shots}</b>\n"
                f"🚩 Угловые: <b>{corners}</b> | ⚡ Индекс: <b>{activity_index}</b>"
                f"{format_stats_line(state_data)}"
            )
            send_telegram(msg)

    if updated:
        save_state(state_data)

if __name__ == "__main__":
    main()
