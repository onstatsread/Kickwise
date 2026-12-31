"""
Kickwise Daily Predictions — v2 (GOAL API + OddStorm/Oddsbook)

Same output (blog posts, Telegram signals) as daily_predictions.py,
but with a fundamentally different — and much more efficient — fetch
pattern:

    OLD (AnnaBet): loop over 61 leagues, ONE /fixtures call PER
    LEAGUE (61 calls), then ONE /predict call per match.

    NEW (GOAL API): ONE /fixtures-v2 call gets every match across all
    61 leagues in a single request, then ONE /predict-v2 call per
    match (same as before for the predict step).

All HTML formatting, Double Chance signal detection, Blogger posting,
and Telegram notification logic is IMPORTED UNCHANGED from
daily_predictions.py — only the fetch layer differs. This keeps the
two pipelines' output format identical, so they can be compared
side-by-side or swapped without touching downstream logic.
"""

import requests
from datetime import date, datetime, timedelta

from daily_predictions import (
    BACKEND_URL, BLOG_ID, BLOG_ID_2, BLOG2_ENABLED,
    CLIENT_ID_2, CLIENT_SECRET_2, REFRESH_TOKEN_2,
    format_match_html, meets_blog2_standard,
    check_double_chance_signal, refine_double_chance_signal,
    check_double_chance_signal_2, check_double_chance_signal_3,
    passes_double_chance_extra_filter, passes_dominance_ratio_filter,
    send_telegram_notification, post_to_blogger, get_access_token,
    check_watch_list_1, check_watch_list_2, WATCHLIST1_ONLY_2HC_PICKS,
    standard_pick_risk_line,
    check_under_list_3,
    check_over_list_4,
    multiple_candidate_leg, build_daily_multiple_message,
    draw_ratio_check,
    pred2_list_card,
    fav2_candidate, build_fav2_message,
    build_pred1_text, build_pred2_text, pred2_color,
    _load_extra_bots, _post_to_bot,
)

# Low Ratio Under List: draw ratio must be below this (negatives included)
LOW_RATIO_UNDER_MAX = 0.3

# ============================================================
# MARKET DRAW LISTS — TRACKING ONLY (Dec 2026 analysis, 4,790 scored
# matches; rules found on Sep 11-Nov 16, checked on Nov 17-Dec 21).
# All four use the BOOKMAKER'S draw odds (market_odds). Matches with no
# market odds are skipped. Rules were mined from many combinations, so
# expect weaker results going forward. Re-test after 3-4 weeks.
#   1. Underdog double chance : market fav > 1.67 and market draw <= 3.25
#        72% won overall (76% newer), price ~1.45, ROI ~ +4%
#   2. Draw                    : market fav > 2.30 and market draw <= 3.10
#        43% old / 50% new vs ~26% normally (only ~180 matches)
#   3. Under 2.5               : model draw odds <= 8.62 and market draw <= 3.25
#        56% old / 66% new vs ~48% normally
#   4. Over 2.5                : value signal blank and market draw > 4.30
#        66% old / 71% new vs ~52% normally
# NOT A GUARANTEE. No goals-market odds were available, so lists 3-4 are
# not checked against prices. The "underdog" in list 1 is the side with
# the higher MODEL odds.
# ============================================================
MDL_DOG_FAV_MIN, MDL_DOG_DRAW_MAX = 1.67, 3.25
MDL_DRAW_FAV_MIN, MDL_DRAW_DRAW_MAX = 2.30, 3.10
MDL_UNDER_MODEL_DRAW_MAX, MDL_UNDER_MKT_DRAW_MAX = 8.62, 3.25
MDL_OVER_MKT_DRAW_MIN = 4.30


def _num(v):
    return v if isinstance(v, (int, float)) and v == v and v > 0 else None


def market_draw_lists(pred, league_name, home, away, match_time):
    """Returns {"dogdc": card, "draw": card, "under": card, "over": card} for the lists this match qualifies for."""
    mk = pred.get("market_odds") or {}
    mh, md, ma = _num(mk.get("home_odds")), _num(mk.get("draw_odds")), _num(mk.get("away_odds"))
    if not (mh and md and ma):
        return {}
    mo = pred.get("odds") or pred.get("oddsr") or {}
    oh, od, oa = _num(mo.get("home_odds")), _num(mo.get("draw_odds")), _num(mo.get("away_odds"))
    mkt_fav = min(mh, ma)
    head = f"🕐 {match_time} | {league_name}\n👥 {home} vs {away}\n"
    mkt_line = f"💰 Market: Home {mh} | Draw {md} | Away {ma}"
    out = {}

    if oh and oa and mkt_fav > MDL_DOG_FAV_MIN and md <= MDL_DOG_DRAW_MAX:
        if oh <= oa:   # model favourite is home -> underdog is away
            team, dog_odds = away, ma
        else:
            team, dog_odds = home, mh
        dc_price = 1 / (1 / dog_odds + 1 / md)
        out["dogdc"] = head + f"🛡️ {team} win or draw (est. odds {dc_price:.2f})\n" + mkt_line

    if mkt_fav > MDL_DRAW_FAV_MIN and md <= MDL_DRAW_DRAW_MAX:
        out["draw"] = head + f"🤝 Draw @ {md}\n" + mkt_line

    if od and od <= MDL_UNDER_MODEL_DRAW_MAX and md <= MDL_UNDER_MKT_DRAW_MAX:
        b46 = pred.get("b46") or pred.get("b46r") or "—"
        out["under"] = head + f"⬇️ Under 2.5\n📋 B46: {b46}\n" + mkt_line

    if not (pred.get("value_signal") or {}).get("under") and md > MDL_OVER_MKT_DRAW_MIN:
        b46 = pred.get("b46") or pred.get("b46r") or "—"
        out["over"] = head + f"⬆️ Over 2.5\n📋 B46: {b46}\n" + mkt_line

    return out


def ou25_model_pcts(pred):
    """(over %, under %) from the model O/U 2.5, or None if unavailable."""
    ou = pred.get("ou25") or {}
    over_p, under_p = ou.get("over_pct"), ou.get("under_pct")
    if not isinstance(over_p, (int, float)) or not isinstance(under_p, (int, float)):
        # data source gave no percentages -> work them out from the model odds
        oo, uo = ou.get("over_odds"), ou.get("under_odds")
        if isinstance(oo, (int, float)) and isinstance(uo, (int, float)) and oo > 0 and uo > 0:
            total = 1 / oo + 1 / uo
            return 100 / oo / total, 100 / uo / total
        return None
    return over_p, under_p


def wl1_extra_lines(pred):
    """Watch List 1 extras: O/U 2.5 Model as percentages, Prediction 1 yes/no, and Prediction 2 yes/no plus its colour when it exists, and whether the value Signal is present (yes/no)."""
    pcts = ou25_model_pcts(pred)
    if pcts is None:
        ou_line = "⚽ O/U 2.5 Model: —"
    else:
        ou_line = f"⚽ O/U 2.5 Model: Over {pcts[0]:.0f}% | Under {pcts[1]:.0f}%"
    p1 = "Yes" if build_pred1_text(pred) else "No"
    if build_pred2_text(pred):
        _name, _dot = pred2_color(pred)
        p2 = f"Yes {_dot} {_name}"
    else:
        p2 = "No"
    sig = "Yes" if (pred.get("value_signal") or {}).get("under") else "No"
    return f"{ou_line}\n🎯 Prediction 1: {p1} | Prediction 2: {p2}\n📡 Signal: {sig}"


# ============================================================
# WATCH LIST 1 — "BADASS" FILTER. A Watch List 1 match is also sent to the
# extra Telegram bot whose name contains BADASS_BOT_NAME when ALL are true:
#   1. model O/U 2.5 under % is bigger than over %
#   2. Prediction 2 colour is not black (no Prediction 2 = no colour = fine)
#   3. Prediction 1 OR Prediction 2 exists (either one is "Yes")
# ============================================================
BADASS_BOT_NAME = "badass"


def wl1_badass_ok(pred):
    pcts = ou25_model_pcts(pred)
    if pcts is None or not pcts[1] > pcts[0]:
        return False
    has_p1 = bool(build_pred1_text(pred))
    has_p2 = bool(build_pred2_text(pred))
    if has_p2 and pred2_color(pred)[0] == "black":
        return False
    return has_p1 or has_p2


def send_to_named_bot(name_part, message):
    """Send a message to the extra bot(s) whose name contains name_part (any list setting)."""
    sent = False
    for bot in _load_extra_bots():
        if name_part.lower() in bot["name"].lower():
            _post_to_bot(bot["name"], bot["token"], bot["chat_id"], message)
            sent = True
    if not sent:
        print(f"⚠️ No extra bot with '{name_part}' in its name was found in TELEGRAM_BOTS — badass list not sent.")


def get_fixtures_v2(date_str):
    """
    ONE call gets every match across all 61 active leagues, grouped
    by Kickwise "Country - League" name — replaces 61 separate
    per-league /fixtures calls.
    """
    try:
        r = requests.get(
            f"{BACKEND_URL}/fixtures-v2",
            params={"date": date_str},
            timeout=120,
        )
        r.raise_for_status()
        data = r.json()
        return data.get("leagues", {})
    except Exception as e:
        print(f"⚠️ get_fixtures_v2 failed: {e}")
        return {}


def get_prediction_v2(league_name, home, away, date_str, retries=2):
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            r = requests.get(
                f"{BACKEND_URL}/predict-v2",
                params={"league": league_name, "home": home, "away": away, "date": date_str},
                timeout=180,
            )
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last_error = e
            if attempt < retries:
                print(f"    ⏳ Attempt {attempt} failed for {home} vs {away} ({e}) — retrying...")
    print(f"    ❌ Failed to get prediction for {home} vs {away} after {retries} attempts: {last_error}")
    return None


def main():
    today = (datetime.utcnow() + timedelta(hours=1)).date()
    date_str = str(today)  # GOAL API wants YYYY-MM-DD, not AnnaBet's "D Mon" format
    today_display = today.strftime("%A, %B %d %Y")

    print(f"🚀 Kickwise Daily Predictions v2 (GOAL API) — {today_display}")

    all_html = f"""
<div style="background:#0A3D1F;color:#AAFF3C;padding:16px;border-radius:8px;font-family:Arial,sans-serif;text-align:center">
  <h2 style="margin:0;font-size:24px">⚽ Kickwise Daily Predictions</h2>
  <p style="margin:4px 0;color:#fff">{today_display}</p>
  <p style="margin:4px 0;font-size:12px;color:#aaa">Predictions powered by A_mix2 Model | Data from GOAL API + OddStorm</p>
</div>
"""

    print("📡 Fetching all fixtures in ONE call...")
    leagues_data = get_fixtures_v2(date_str)
    print(f"  Found matches in {len(leagues_data)} leagues")

    all_matches = []
    seen_matches = set()

    for league_name, fixtures in leagues_data.items():
        if not fixtures:
            continue
        print(f"  📌 {league_name}: {len(fixtures)} match(es)")
        for fix in fixtures:
            home = (fix.get("home") or "").strip()
            away = (fix.get("away") or "").strip()
            if not home or not away:
                continue

            dedup_key = (league_name, home.lower(), away.lower())
            if dedup_key in seen_matches:
                print(f"    ⚠️ Skipping duplicate: {home} vs {away} ({league_name})")
                continue
            seen_matches.add(dedup_key)

            all_matches.append({
                "league_name": league_name,
                "fix": {
                    "time": fix.get("time") or "TBD",
                    "home": home,
                    "away": away,
                },
            })

    def sort_key(m):
        t = m["fix"].get("time", "")
        return t if t and t != "TBD" else "99:99"

    all_matches.sort(key=sort_key)

    total_matches = 0
    failed_matches = 0
    na_matches = 0
    current_time = None

    blog2_html = f"""
<div style="background:#0A3D1F;color:#AAFF3C;padding:16px;border-radius:8px;font-family:Arial,sans-serif;text-align:center">
  <h2 style="margin:0;font-size:24px">⚽ Kickwise Standard Picks</h2>
  <p style="margin:4px 0;color:#fff">{today_display}</p>
  <p style="margin:4px 0;font-size:12px;color:#aaa">Filtered picks meeting the standard | Data from GOAL API + OddStorm</p>
</div>
"""
    blog2_matches = 0
    blog2_current_time = None
    blog2_notify_cards = []
    dc_notify_cards = []
    dc2_notify_cards = []
    dc3_notify_cards = []
    wl1_notify_cards = []   # watch list 1: flagged 2-handicap picks
    wl1_clean_cards = []    # watch list 1: 2-handicap picks with no flags
    wl1_badass_cards = []   # watch list 1 matches passing the badass filter
    wl2_danger_cards = []   # watch list 2: 2-3 flags
    wl2_caution_cards = []  # watch list 2: 1 flag
    wl2_clean_cards = []    # watch list 2: 0 flags
    under3_cards = []       # watch list 3 UNDER picks
    over4_cards = []        # watch list 4 OVER picks
    multiple_legs = []      # Daily Multiple eligible legs
    drawratio_cards = []    # Draw Ratio List matches
    pred2_cards = []        # Prediction 2 List matches
    fav2_items = []        # Favourite +2 Handicap List picks
    low_ratio_under_cards = []  # Low Ratio Under List matches
    mdl_cards = {"dogdc": [], "draw": [], "under": [], "over": []}  # Market Draw Lists

    for m in all_matches:
        pred = get_prediction_v2(m["league_name"], m["fix"]["home"], m["fix"]["away"], date_str)

        if pred is None or pred.get("error"):
            failed_matches += 1
            continue

        if all(
            (pred.get(k) or "N/A") in ("N/A", "", "None")
            for k in ["d70", "b120", "c120", "d64", "b46"]
        ):
            print(f"    ⚠️ Skipping {m['fix']['home']} vs {m['fix']['away']} (all N/A)")
            na_matches += 1
            continue

        try:
            match_html = format_match_html(m["league_name"], m["fix"], pred)
        except Exception as e:
            # one malformed prediction must not stop the whole daily run
            print(f"    ❌ Could not format {m['fix']['home']} vs {m['fix']['away']}: {type(e).__name__}: {e}")
            failed_matches += 1
            continue
        if match_html:
            match_time = m["fix"].get("time", "TBD")
            if match_time != current_time:
                current_time = match_time
                all_html += f'\n<div style="background:#2C3E50;color:#AAFF3C;padding:8px 12px;margin:16px 0 4px;border-radius:4px;font-family:Arial;font-weight:bold;font-size:15px">🕐 {match_time}</div>\n'
            all_html += match_html
            total_matches += 1

            if BLOG2_ENABLED and meets_blog2_standard(pred):
                if match_time != blog2_current_time:
                    blog2_current_time = match_time
                    blog2_html += f'\n<div style="background:#2C3E50;color:#AAFF3C;padding:8px 12px;margin:16px 0 4px;border-radius:4px;font-family:Arial;font-weight:bold;font-size:15px">🕐 {match_time}</div>\n'
                blog2_html += match_html
                blog2_matches += 1

                value_signal = pred.get("value_signal") or {}
                ou25_value_signal = pred.get("ou25_value_signal") or {}
                b46_out = pred.get("b46") or pred.get("b46r") or "—"
                blog2_notify_cards.append(
                    f"🕐 {match_time} | {m['league_name']}\n"
                    f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                    f"⚡ Decision: {value_signal.get('decision') or '—'}\n"
                    f"📋 B46: {b46_out}\n"
                    f"📈 O/U Result: {ou25_value_signal.get('result') or '—'}\n"
                    f"🧭 Prediction 3: {pred.get('prediction_3') or '—'}\n"
                    f"{standard_pick_risk_line(pred)}"
                )

            value_pct = pred.get("value_pct") or {}

            wl1_signals = []  # 2-handicap picks from DC1/DC2/DC3 for this match
            wl2_signals = []  # ALL picks from DC1/DC2/DC3 for this match

            dc_side = check_double_chance_signal(pred)
            if dc_side:
                dc_signal = refine_double_chance_signal(pred, dc_side)
                if (
                    dc_signal
                    and passes_double_chance_extra_filter(value_pct)
                    and passes_dominance_ratio_filter(value_pct)
                ):
                    wl2_signals.append(f"DC1: {dc_signal}")
                    if "2-handicap" in dc_signal:
                        wl1_signals.append(f"DC1: {dc_signal}")
                    dc_notify_cards.append(
                        f"🕐 {match_time} | {m['league_name']}\n"
                        f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                        f"🎯 Signal: {dc_signal}\n"
                        f"📈 Value: Home {value_pct.get('home')}% | "
                        f"Draw {value_pct.get('draw')}% | "
                        f"Away {value_pct.get('away')}%"
                    )

            dc2_result = check_double_chance_signal_2(pred)
            if (
                dc2_result
                and passes_double_chance_extra_filter(value_pct)
                and passes_dominance_ratio_filter(value_pct)
            ):
                wl2_signals.append(f"DC2: {dc2_result}")
                if "2-handicap" in dc2_result:
                    wl1_signals.append(f"DC2: {dc2_result}")
                model_odds = pred.get("odds") or {}
                dc2_notify_cards.append(
                    f"🕐 {match_time} | {m['league_name']}\n"
                    f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                    f"🎯 Signal: {dc2_result}\n"
                    f"💰 Model Odds: Home {model_odds.get('home_odds')} | "
                    f"Away {model_odds.get('away_odds')}\n"
                    f"📈 Value: Home {value_pct.get('home')}% | "
                    f"Away {value_pct.get('away')}%"
                )

            dc3_result = check_double_chance_signal_3(pred)
            if (
                dc3_result
                and passes_double_chance_extra_filter(value_pct)
                and passes_dominance_ratio_filter(value_pct)
            ):
                wl2_signals.append(f"DC3: {dc3_result}")
                if "2-handicap" in dc3_result:
                    wl1_signals.append(f"DC3: {dc3_result}")
                model_odds = pred.get("odds") or {}
                value_signal = pred.get("value_signal") or {}
                dc3_notify_cards.append(
                    f"🕐 {match_time} | {m['league_name']}\n"
                    f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                    f"🎯 Signal: {dc3_result}\n"
                    f"⚡ H/D/A Decision: {value_signal.get('decision') or '—'}\n"
                    f"💰 Model Odds: Home {model_odds.get('home_odds')} | "
                    f"Draw {model_odds.get('draw_odds')} | "
                    f"Away {model_odds.get('away_odds')}"
                )

            # Watch List 1 — red flags on the bot's own 2-handicap picks
            wl1_flags = []  # reset for every match
            if wl1_signals or not WATCHLIST1_ONLY_2HC_PICKS:
                wl1_flags = check_watch_list_1(pred, m["league_name"])
                if not wl1_flags and wl1_signals:
                    # 2-handicap pick with no red flags -> clean list
                    b46_clean = pred.get("b46") or pred.get("b46r") or "—"
                    wl1_notify_clean = (
                        f"🕐 {match_time} | {m['league_name']}\n"
                        f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                        f"🎯 Picks: {' | '.join(wl1_signals)}\n"
                        f"📋 B46: {b46_clean}\n"
                        f"{wl1_extra_lines(pred)}"
                    )
                    wl1_clean_cards.append(wl1_notify_clean)
                if wl1_flags:
                    model_odds = pred.get("odds") or {}
                    value_pct = pred.get("value_pct") or {}
                    b46_wl = pred.get("b46") or pred.get("b46r") or "—"
                    picks_line = " | ".join(wl1_signals) if wl1_signals else "—"
                    wl1_notify_cards.append(
                        f"🕐 {match_time} | {m['league_name']}\n"
                        f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                        f"🎯 Picks: {picks_line}\n"
                        f"📋 B46: {b46_wl}\n"
                        f"🚩 Flags: {', '.join(wl1_flags)}\n"
                        f"💰 Draw: odds {model_odds.get('draw_odds')} | "
                        f"value {value_pct.get('draw')}%\n"
                        f"{wl1_extra_lines(pred)}"
                    )

            # Watch List 1 — Badass filter (see WATCH LIST 1 BADASS FILTER block)
            try:
                if (wl1_flags or wl1_signals) and wl1_badass_ok(pred):
                    _ba_b46 = pred.get("b46") or pred.get("b46r") or "—"
                    _ba_status = f"🚩 Flags: {', '.join(wl1_flags)}" if wl1_flags else "✅ No flags"
                    wl1_badass_cards.append(
                        f"🕐 {match_time} | {m['league_name']}\n"
                        f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                        f"🎯 Picks: {' | '.join(wl1_signals) if wl1_signals else '—'}\n"
                        f"📋 B46: {_ba_b46}\n"
                        f"{_ba_status}\n"
                        f"{wl1_extra_lines(pred)}"
                    )
            except Exception as e:
                print(f"    ⚠️ badass filter failed for {m['fix']['home']} vs {m['fix']['away']}: {type(e).__name__}: {e}")

            # Watch List 2 — red flags on every DC1/DC2/DC3 pick
            if wl2_signals:
                wl2_side = wl2_signals[0].split(": ", 1)[1].split()[0].lower()
                wl2_flags = check_watch_list_2(pred, wl2_side)
                b46_wl2 = pred.get("b46") or pred.get("b46r") or "—"
                wl2_head = (
                    f"🕐 {match_time} | {m['league_name']}\n"
                    f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                    f"🎯 Picks: {' | '.join(wl2_signals)}\n"
                    f"📋 B46: {b46_wl2}"
                )
                if len(wl2_flags) >= 2:
                    wl2_danger_cards.append(wl2_head + f"\n🚩 Flags ({len(wl2_flags)}): " + "; ".join(wl2_flags))
                elif len(wl2_flags) == 1:
                    wl2_caution_cards.append(wl2_head + f"\n⚠️ Flag (1): {wl2_flags[0]}")
                else:
                    wl2_clean_cards.append(wl2_head)


            # Watch List 3 UNDER — B46 3goals or less + evenly matched game
            if check_under_list_3(pred):
                u3_odds = pred.get("odds") or pred.get("oddsr") or {}
                u3_b46 = pred.get("b46") or pred.get("b46r") or "—"
                under3_cards.append(
                    f"🕐 {match_time} | {m['league_name']}\n"
                    f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                    f"📋 B46: {u3_b46}\n"
                    f"💰 Model Odds: Home {u3_odds.get('home_odds')} | "
                    f"Draw {u3_odds.get('draw_odds')} | "
                    f"Away {u3_odds.get('away_odds')}"
                )


            # Watch List 4 OVER — B46 4goals+ and an evenly matched game
            if check_over_list_4(pred):
                o4_odds = pred.get("odds") or pred.get("oddsr") or {}
                o4_b46 = pred.get("b46") or pred.get("b46r") or "—"
                over4_cards.append(
                    f"🕐 {match_time} | {m['league_name']}\n"
                    f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                    f"📋 B46: {o4_b46}\n"
                    f"💰 Model Odds: Home {o4_odds.get('home_odds')} | "
                    f"Draw {o4_odds.get('draw_odds')} | "
                    f"Away {o4_odds.get('away_odds')}"
                )


            # Daily Multiple — collect eligible legs (see DAILY MULTIPLE block)
            _mleg = multiple_candidate_leg(
                pred, m["league_name"], m["fix"]["home"], m["fix"]["away"],
                match_time, wl1_signals,
            )
            if _mleg:
                multiple_legs.append(_mleg)


            # Draw Ratio List — user's formula (see DRAW RATIO LIST block)
            _dr = draw_ratio_check(pred)
            if _dr and _dr["send"]:
                _dr_picks = f"\n🎯 Picks: {' | '.join(wl2_signals)}" if wl2_signals else ""
                _dr_b46 = pred.get("b46") or pred.get("b46r") or "—"
                drawratio_cards.append(
                    f"🕐 {match_time} | {m['league_name']}\n"
                    f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                    f"📐 Ratio: {_dr['ratio']:.2f}  (draw odds {_dr['draw_odds']}, "
                    f"draw value {_dr['draw_value']:+}%)"
                    f"{_dr_picks}\n"
                    f"📋 B46: {_dr_b46}"
                )


            # Low Ratio Under List — ratio below 0.3, O/U result under /
            # under confirmed, and Prediction 2 not black (no Prediction 2 is fine)
            _ratio = (_dr or {}).get("ratio")
            _ou = str((pred.get("ou25_value_signal") or {}).get("result") or "").strip().lower()
            _p2 = build_pred2_text(pred)
            _colour, _dot = pred2_color(pred)
            if (
                _ratio is not None and _ratio < LOW_RATIO_UNDER_MAX
                and _ou in ("under", "under confirmed")
                and not (_p2 and _colour == "black")
            ):
                _p2_line = f"{_p2} {_dot}" if _p2 else "—"
                low_ratio_under_cards.append(
                    f"🕐 {match_time} | {m['league_name']}\n"
                    f"👥 {m['fix']['home']} vs {m['fix']['away']}\n"
                    f"🎯 Prediction 2: {_p2_line}\n"
                    f"📐 Ratio: {_ratio:.2f}\n"
                    f"📈 O/U Result: {_ou}"
                )


            # Market Draw Lists — tracking only (see MARKET DRAW LISTS block)
            try:
                for _k, _card in market_draw_lists(
                    pred, m["league_name"], m["fix"]["home"], m["fix"]["away"], match_time,
                ).items():
                    mdl_cards[_k].append(_card)
            except Exception as e:
                print(f"    ⚠️ market draw lists failed for {m['fix']['home']} vs {m['fix']['away']}: {type(e).__name__}: {e}")


            # Prediction 2 List — needs BOTH Prediction 2 and an H/D/A decision
            _p2card = pred2_list_card(
                pred, m["league_name"], m["fix"]["home"], m["fix"]["away"], match_time,
            )
            if _p2card:
                pred2_cards.append(_p2card)

            # Favourite +2 Handicap List — good-sign / bad-sign score
            _f2 = fav2_candidate(
                pred, m["league_name"], m["fix"]["home"], m["fix"]["away"], match_time,
            )
            if _f2:
                fav2_items.append(_f2)

    if total_matches == 0:
        print("No matches found today.")
        return

    print(f"\n📊 Summary: {total_matches} posted | {na_matches} skipped (genuine N/A) | {failed_matches} dropped (request failed after retries)")
    if BLOG2_ENABLED:
        print(f"📊 Blog 2 (standard picks): {blog2_matches} of {total_matches} matches qualified")

    all_html += f'\n<p style="text-align:center;color:#888;font-size:12px;margin-top:20px">Generated by Kickwise v2 | {today_display} | {total_matches} matches processed</p>'

    print(f"\n📝 Posting {total_matches} matches to Blogger...")
    access_token = get_access_token()
    title = f"⚽ Kickwise Predictions — {today_display}"
    status, result = post_to_blogger(access_token, BLOG_ID, title, all_html)

    if status == 200:
        print(f"✅ Posted successfully! URL: {result.get('url','')}")
    else:
        print(f"❌ Failed to post: {status} — {result}")

    if BLOG2_ENABLED:
        if blog2_matches == 0:
            print("\nℹ️ Blog 2: no matches met the standard today — skipping post.")
        else:
            blog2_html += f'\n<p style="text-align:center;color:#888;font-size:12px;margin-top:20px">Generated by Kickwise v2 | {today_display} | {blog2_matches} matches processed</p>'
            print(f"\n📝 Posting {blog2_matches} matches to Blog 2...")
            access_token_2 = get_access_token(CLIENT_ID_2, CLIENT_SECRET_2, REFRESH_TOKEN_2)
            title_2 = f"⚽ Kickwise Standard Picks — {today_display}"
            status_2, result_2 = post_to_blogger(access_token_2, BLOG_ID_2, title_2, blog2_html)

            if status_2 == 200:
                print(f"✅ Blog 2 posted successfully! URL: {result_2.get('url','')}")
                cards_text = "\n\n".join(blog2_notify_cards)
                notify_message = (
                    f"⚽ Kickwise Standard Picks — {today_display}\n"
                    f"{blog2_matches} match(es) qualified\n\n"
                    f"{cards_text}\n\n"
                    f"{result_2.get('url','')}"
                )
                send_telegram_notification(notify_message, "standard")
            else:
                print(f"❌ Blog 2 failed to post: {status_2} — {result_2}")

    if dc_notify_cards:
        dc_cards_text = "\n\n".join(dc_notify_cards)
        dc_message = (
            f"🎯 Kickwise Double Chance Signals — {today_display}\n"
            f"{len(dc_notify_cards)} match(es) flagged\n\n"
            f"{dc_cards_text}"
        )
        send_telegram_notification(dc_message, "dc1")
    else:
        print("\nℹ️ Double chance signal: no matches flagged today.")

    if dc2_notify_cards:
        dc2_cards_text = "\n\n".join(dc2_notify_cards)
        dc2_message = (
            f"🎯 Kickwise Double Chance Signal 2 — {today_display}\n"
            f"{len(dc2_notify_cards)} match(es) flagged\n\n"
            f"{dc2_cards_text}"
        )
        send_telegram_notification(dc2_message, "dc2")
    else:
        print("\nℹ️ Double chance signal 2: no matches flagged today.")

    if dc3_notify_cards:
        dc3_cards_text = "\n\n".join(dc3_notify_cards)
        dc3_message = (
            f"🎯 Kickwise Double Chance Signal 3 — {today_display}\n"
            f"{len(dc3_notify_cards)} match(es) flagged\n\n"
            f"{dc3_cards_text}"
        )
        send_telegram_notification(dc3_message, "dc3")
    else:
        print("\nℹ️ Double chance signal 3: no matches flagged today.")

    if wl1_notify_cards or wl1_clean_cards:
        wl1_parts = [f"⚠️ Kickwise Watch List 1 — {today_display}"]
        if wl1_notify_cards:
            wl1_parts.append(
                f"🚩 FLAGGED — {len(wl1_notify_cards)} match(es), extra caution\n\n"
                + "\n\n".join(wl1_notify_cards)
            )
        else:
            wl1_parts.append("🚩 FLAGGED — none today")
        if wl1_clean_cards:
            wl1_parts.append(
                f"✅ CLEAN (no flags) — {len(wl1_clean_cards)} 2-handicap pick(s)\n\n"
                + "\n\n".join(wl1_clean_cards)
            )
        else:
            wl1_parts.append("✅ CLEAN (no flags) — none today")
        send_telegram_notification("\n\n".join(wl1_parts), "wl1")
    else:
        print("\nℹ️ Watch list 1: no 2-handicap picks today.")

    if wl1_badass_cards:
        send_to_named_bot(
            BADASS_BOT_NAME,
            f"🔥 Kickwise Watch List 1 — Badass Filter — {today_display}\n"
            f"{len(wl1_badass_cards)} match(es): under % bigger than over % + "
            "Prediction 2 not black + Prediction 1 or 2 present\n\n"
            + "\n\n".join(wl1_badass_cards),
        )
    else:
        print("\nℹ️ Watch list 1 badass filter: no matches today.")

    if wl2_danger_cards or wl2_caution_cards or wl2_clean_cards:
        wl2_parts = [f"⚠️ Kickwise Watch List 2 — {today_display}"]
        if wl2_danger_cards:
            wl2_parts.append(
                f"🚩 DANGER (2-3 flags) — {len(wl2_danger_cards)} pick(s)\n\n"
                + "\n\n".join(wl2_danger_cards)
            )
        else:
            wl2_parts.append("🚩 DANGER (2-3 flags) — none today")
        if wl2_caution_cards:
            wl2_parts.append(
                f"⚠️ CAUTION (1 flag) — {len(wl2_caution_cards)} pick(s)\n\n"
                + "\n\n".join(wl2_caution_cards)
            )
        else:
            wl2_parts.append("⚠️ CAUTION (1 flag) — none today")
        if wl2_clean_cards:
            wl2_parts.append(
                f"⚪ NO FLAGS — {len(wl2_clean_cards)} pick(s) (not a guarantee)\n\n"
                + "\n\n".join(wl2_clean_cards)
            )
        else:
            wl2_parts.append("⚪ NO FLAGS — none today")
        send_telegram_notification("\n\n".join(wl2_parts), "wl2")
    else:
        print("\nℹ️ Watch list 2: no double chance picks today.")

    if under3_cards:
        under3_message = (
            f"🎯 Kickwise Watch List 3 UNDER — {today_display}\n"
            f"{len(under3_cards)} match(es): B46 3goals or less + evenly matched\n\n"
            + "\n\n".join(under3_cards)
        )
        send_telegram_notification(under3_message, "wl3")
    else:
        print("\nℹ️ Watch list 3 UNDER: no matches today.")

    if over4_cards:
        over4_message = (
            f"🎯 Kickwise Watch List 4 OVER — {today_display}\n"
            f"{len(over4_cards)} match(es): B46 4goals+ and evenly matched\n\n"
            + "\n\n".join(over4_cards)
        )
        send_telegram_notification(over4_message, "wl4")
    else:
        print("\nℹ️ Watch list 4 OVER: no matches today.")

    send_telegram_notification(
        build_daily_multiple_message(multiple_legs, today_display), "multiple"
    )

    if drawratio_cards:
        drawratio_message = (
            f"📐 Kickwise Draw Ratio List — {today_display}\n"
            f"{len(drawratio_cards)} match(es) with ratio below 0 (draw value positive)\n\n"
            + "\n\n".join(drawratio_cards)
        )
        send_telegram_notification(drawratio_message, "dratio")
    else:
        print("\nℹ️ Draw ratio list: no matches today.")

    if low_ratio_under_cards:
        low_ratio_under_message = (
            f"🔻 Kickwise Low Ratio Under List — {today_display}\n"
            f"{len(low_ratio_under_cards)} match(es): ratio below {LOW_RATIO_UNDER_MAX} "
            "+ under + Prediction 2 not black\n\n"
            + "\n\n".join(low_ratio_under_cards)
        )
        # same Telegram destination as the Draw Ratio List
        send_telegram_notification(low_ratio_under_message, "dratio")
    else:
        print("\nℹ️ Low ratio under list: no matches today.")

    if any(mdl_cards.values()):
        _titles = {
            "dogdc": "🛡️ UNDERDOG WIN OR DRAW (~72% won, odds ~1.45)",
            "draw": "🤝 DRAW (~45%, odds ~3.0, small sample)",
            "under": "⬇️ UNDER 2.5 (~60%)",
            "over": "⬆️ OVER 2.5 (~68%)",
        }
        _parts = [
            f"📊 Kickwise Market Draw Lists — {today_display}\n"
            "TRACKING ONLY — rules from Sep-Dec 2026 data. Not a guarantee; "
            "check real prices first."
        ]
        for _k in ("dogdc", "draw", "under", "over"):
            if mdl_cards[_k]:
                _parts.append(f"{_titles[_k]} — {len(mdl_cards[_k])} match(es)\n\n" + "\n\n".join(mdl_cards[_k]))
            else:
                _parts.append(f"{_titles[_k]} — none today")
        send_telegram_notification("\n\n".join(_parts), "dratio")
    else:
        print("\nℹ️ Market draw lists: no matches today.")

    if pred2_cards:
        pred2_message = (
            f"🎯 Kickwise Prediction 2 List — {today_display}\n"
            f"{len(pred2_cards)} match(es) with Prediction 2 and an H/D/A decision\n"
            "Colour: ⚫ black = B54 says over | 🔴 red = AA15 is no | 🔷 teal = default\n\n"
            + "\n\n".join(pred2_cards)
        )
        send_telegram_notification(pred2_message, "pred2")
    else:
        print("\nℹ️ Prediction 2 list: no matches today.")

    if fav2_items:
        send_telegram_notification(build_fav2_message(fav2_items, today_display), "fav2")
    else:
        print("\nℹ️ Favourite +2 list: no qualifying matches today.")


if __name__ == "__main__":
    main()
