#!/usr/bin/env python3
"""Undervisited Radar: rank the next Roblox breakout.

Reads one snapshot ({"snapshot_date": ..., "games": [...]}) from each
<input>/<id>.in file and writes {"ranked": [...]} to <output>/<id>.out.

An eligible game (visits < 25,000) breaks out when its visits plus its
visits over the next 30 days reach 100,000, so a pick needs both a high
enough recent daily level and sustained growth. The ranker therefore:

* estimates sustained growth from the log-slope of daily visits, weighting
  the first week's slope (steady growers) over the whole-window slope, so a
  one-day late spike does not count as growth;
* discounts growth that only appears late, and games whose biggest day is
  a large share of their 14-day total (spike, not a trend);
* discounts very new launches, whose short history makes any slope
  unreliable (launch ramps look like growth);
* scales growth by staying power: favorites share and session length;
* projects 30-day visits as 30 * (last-3-day mean) * exp(14 * effective
  growth) -- growth compounds for about two weeks of effect, not thirty,
  because observed growth decays -- and requires the projection to clear
  the headroom (100,000 - visits) by a margin;
* sets that margin from the platform-wide drift of the snapshot (the
  median log-slope of the big, ineligible games): viral weeks drift up and
  the bar drops, quiet weeks drift down and it rises, and in a week as weak
  as the no-breakout practice weeks the bar is high enough that nothing
  qualifies, so the answer is the empty list.

Stdlib only, no network, deterministic, well under the 2 s cap.
"""

import json
import math
import os
import sys

ELIGIBLE_MAX = 25000
BREAKOUT_AT = 100000
MAX_PICKS = 10

# Tuned on the 12 public practice snapshots (dev: 13/13 pass, all three
# no-breakout weeks empty). See README for the per-case scores.
W_EARLY = 0.6          # weight of first-week log-slope in sustained growth
SPIKE_K = 3.0          # late-spike discount strength
SPIKE_W = 1.6          # max-day-share penalty strength
SPIKE_FREE = 0.22      # max-day share below which there is no penalty
THIN_MULT = 0.6        # slope discount when the first week has <3 nonzero days
GE_CAP = 0.15          # cap on quality-scaled effective daily growth
Q_FAV_HI = 1.6         # cap on the favorites-share quality factor
Q_SESS_HI = 1.4        # cap on the session-length quality factor
Q_HI = 1.3             # cap on the combined quality factor
NEW_MID = 0.6          # growth discount, 3-6 nonzero days of history
NEW_LOW = 0.35         # growth discount, fewer than 3 nonzero days
EFF_DAYS = 14.0        # effective compounding horizon of the projection
HR0 = 0.8              # headroom bar at zero platform drift
HR_DRIFT = 50.0        # how much the bar moves per unit of drift
HR_LO = 0.7            # lowest headroom bar (viral weeks)
HR_HI = 2.0            # highest headroom bar (weakest weeks)
G0 = 0.04              # minimum sustained growth at zero drift
G_DRIFT = 1.0          # how much the growth floor moves per unit of drift
G_LO = 0.03            # lowest growth floor
G_HI = 0.10            # highest growth floor
L_MIN = 150.0          # minimum last-3-day mean daily visits
FAV_MIN = 0.02         # minimum favorites share
RANK_CAP = 2.0         # ranking headroom is capped so absurd projections
                       # cannot outrank solid growers


def median(values):
    vals = sorted(values)
    n = len(vals)
    if n == 0:
        return 0.0
    if n % 2:
        return float(vals[n // 2])
    return (vals[n // 2 - 1] + vals[n // 2]) / 2.0


def log_slope(daily, lo, hi):
    """Slope of log(daily visits) over days [lo, hi), skipping zero days."""
    xs = []
    ys = []
    for i in range(lo, hi):
        if i < len(daily) and daily[i] > 0:
            xs.append(i)
            ys.append(math.log(daily[i]))
    if len(xs) < 2:
        return 0.0
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if den <= 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def sustained_growth(daily):
    """Daily log-growth that is sustained across the window, not a spike."""
    n = len(daily)
    first_week_nonzero = sum(1 for x in daily[:7] if x > 0)
    s_early = log_slope(daily, 0, 7)
    s_all = log_slope(daily, 0, n)
    s_late = log_slope(daily, 7, n)
    if first_week_nonzero >= 3:
        g = W_EARLY * s_early + (1.0 - W_EARLY) * s_all
        # Growth that only shows up in the second week is a spike fading,
        # not a trend: discount it.
        if s_late > s_early + 0.12:
            g *= math.exp(-SPIKE_K * (s_late - s_early - 0.12))
    else:
        # Too little early history for the early slope to mean anything;
        # the whole-window slope of a launch ramp overstates growth.
        g = s_all * THIN_MULT
    total = sum(daily)
    if total > 0:
        max_share = max(daily) / total
        # One huge day is a spike, not staying power.
        penalty = 1.0 - SPIKE_W * max(0.0, max_share - SPIKE_FREE)
        g *= max(0.25, penalty)
    return max(0.0, min(g, 0.30))


def quality_factor(game):
    """Staying power: favorites share and session length, capped."""
    visits = game.get("visits") or 0
    fav = (game.get("favorites") or 0) / visits if visits > 0 else 0.0
    sess = game.get("avg_session_min") or 0.0
    q_fav = min(max(fav / 0.06, 0.4), Q_FAV_HI)
    q_sess = min(max(sess / 14.0, 0.6), Q_SESS_HI)
    return min(max(q_fav * q_sess, 0.4), Q_HI), fav


def project(game):
    """Projected 30-day visits and the gates' raw growth, or None."""
    daily = game.get("daily_visits") or []
    if not daily:
        return None
    visits = game.get("visits") or 0
    last3 = sum(daily[-3:]) / float(min(3, len(daily)))
    growth = sustained_growth(daily)
    quality, fav = quality_factor(game)
    eff = min(growth * quality, GE_CAP)
    nonzero = sum(1 for x in daily if x > 0)
    if nonzero < 7:
        eff *= NEW_MID if nonzero >= 3 else NEW_LOW
    projected = 30.0 * last3 * math.exp(EFF_DAYS * eff)
    return projected, growth, fav, last3, eff


def week_drift(games):
    """Platform-wide drift: median log-slope of the big (ineligible) games."""
    big = [g for g in games if (g.get("visits") or 0) >= ELIGIBLE_MAX]
    pool = big if big else games
    slopes = []
    for g in pool:
        daily = g.get("daily_visits") or []
        if daily:
            slopes.append(log_slope(daily, 0, len(daily)))
    return median(slopes) if slopes else 0.0


def rank_snapshot(snapshot):
    games = snapshot.get("games") or []
    drift = week_drift(games)
    headroom_bar = min(max(HR0 - HR_DRIFT * drift, HR_LO), HR_HI)
    growth_floor = min(max(G0 - G_DRIFT * drift, G_LO), G_HI)
    scored = []
    for game in games:
        visits = game.get("visits") or 0
        if visits >= ELIGIBLE_MAX:
            continue
        result = project(game)
        if result is None:
            continue
        projected, growth, fav, last3, eff = result
        headroom = projected / max(BREAKOUT_AT - visits, 1)
        if (growth >= growth_floor and last3 >= L_MIN
                and headroom >= headroom_bar and fav >= FAV_MIN):
            score = math.log(min(max(headroom, 1e-9), RANK_CAP))
            # Games tied at the ranking cap are ordered by stronger
            # effective growth, not by id order.
            scored.append((-score, -eff, str(game.get("id")), game.get("id")))
    scored.sort()
    return [gid for _, _, _, gid in scored[:MAX_PICKS]]


def main(argv):
    if len(argv) >= 3:
        in_dir, out_dir = argv[1], argv[2]
    else:
        in_dir = os.environ.get("MAKEFUN_INPUT_DIR", "/input")
        out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    try:
        names = sorted(os.listdir(in_dir))
    except OSError:
        return 0
    inputs = [n for n in names if n.endswith(".in")]
    for name in inputs:
        in_path = os.path.join(in_dir, name)
        try:
            with open(in_path, "r", encoding="utf-8") as fh:
                snapshot = json.load(fh)
        except (OSError, ValueError):
            snapshot = {"games": []}
        ranked = rank_snapshot(snapshot)
        stem = name[:-3]
        out_path = os.path.join(out_dir, stem + ".out")
        try:
            os.makedirs(out_dir, exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as fh:
                json.dump({"ranked": ranked}, fh)
                fh.write("\n")
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
