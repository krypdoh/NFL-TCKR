"""
Author: Paul R. Charovkine <krypdoh@gmail.com>
Program: NFL-TCKR.py
Date: 2026.12.07
Copyright: 2026 Paul R. Charovkine

Description:
NFL ticker application that displays live football game data in a scrolling
ticker bar — logos, colored names, records, scores, down & distance, last
play, QB stats, ball-on, possession, standings, and optional post-game /
league leaders. Data via ESPN public site API. Integrates with Windows AppBar
for docked desktop reservation (same model as MLB-TCKR).
"""

VERSION = "0.1.75"

import ctypes
from ctypes import wintypes
import json
import math
import os
import re
import sys
import time
import datetime
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from PyQt5 import QtWidgets, QtCore, QtGui
try:
    from PyQt5.QtMultimedia import QMediaPlayer, QMediaContent
except ImportError:  # frozen build without QtMultimedia — Windows uses MCI
    QMediaPlayer = None
    QMediaContent = None

# ---------------------------------------------------------------------------
# Windows AppBar (desktop reservation) — mirrored from MLB-TCKR
# ---------------------------------------------------------------------------
ABM_NEW = 0x00000000
ABM_REMOVE = 0x00000001
ABM_QUERYPOS = 0x00000002
ABM_SETPOS = 0x00000003
ABM_ACTIVATE = 0x00000006
ABM_WINDOWPOSCHANGED = 0x00000009
ABE_TOP = 1
WM_APPBAR = 0x0405  # AppBar notification (WM_USER + 5)
ABN_POSCHANGED = 0x00000001


class APPBARDATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uCallbackMessage", wintypes.UINT),
        ("uEdge", wintypes.UINT),
        ("rc", wintypes.RECT),
        ("lParam", wintypes.LPARAM),
    ]

# GUI wake events — VBlank driver posts these (MLB pattern; no QueuedConnection
# from a run()-only QThread, which can freeze scrolling via startTimer).
_GUI_WAKE_EVENT_TYPE = QtCore.QEvent.Type(QtCore.QEvent.registerEventType())
_GUI_WAKE_SCROLL = 6
_GUI_WAKE_VBLANK_FAIL = 7


class _GuiWakeEvent(QtCore.QEvent):
    def __init__(self, code):
        super().__init__(_GUI_WAKE_EVENT_TYPE)
        self.code = code


class _VBlankDriver(QtCore.QThread):
    """Wake the GUI once per hardware VBlank via DwmFlush() (Windows DWM).

    True vsync without OpenGL. On failure (non-Windows / RDP / compositor
    down), posts a fail wake so the ticker starts the QTimer fallback.
    """

    def __init__(self, notify_target=None):
        super().__init__()
        self._running = True
        self._notify_target = notify_target

    def stop(self):
        self._running = False

    def _wake(self, code):
        t = self._notify_target
        if t is None:
            return
        if code == _GUI_WAKE_SCROLL:
            if getattr(t, "_vblank_scroll_pending", False):
                # GUI still owes a tick. Dropping this wake is a skipped
                # refresh; the ticker logs it as a hitch.
                try:
                    t._vblank_drops = int(getattr(t, "_vblank_drops", 0)) + 1
                except Exception:
                    pass
                return
            t._vblank_scroll_pending = True
            t._vblank_posted_mono = time.perf_counter()
        prio = (
            QtCore.Qt.HighEventPriority
            if code == _GUI_WAKE_SCROLL
            else QtCore.Qt.NormalEventPriority
        )
        QtCore.QCoreApplication.postEvent(t, _GuiWakeEvent(code), prio)

    def run(self):
        exit_reason = None
        try:
            dwmapi = ctypes.WinDLL("dwmapi")
            fail_streak = 0
            while self._running:
                result = dwmapi.DwmFlush()
                if result != 0:
                    fail_streak += 1
                    if fail_streak >= 5:
                        exit_reason = f"DwmFlush HRESULT 0x{result & 0xFFFFFFFF:08X}"
                        break
                    time.sleep(0.016)
                    continue
                fail_streak = 0
                if self._running:
                    self._wake(_GUI_WAKE_SCROLL)
        except Exception as exc:
            exit_reason = f"{type(exc).__name__}: {exc}"
        if exit_reason and self._running:
            t = self._notify_target
            if t is not None:
                t._vblank_fail_reason = exit_reason
                self._wake(_GUI_WAKE_VBLANK_FAIL)

# ---------------------------------------------------------------------------
# Paths / config
# ---------------------------------------------------------------------------
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    APP_DIR = sys._MEIPASS
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(APP_DIR)
APPDATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "NFL-TCKR")
SETTINGS_FILE = os.path.join(APPDATA_DIR, "NFL-TCKR.Settings.json")
LOGO_DIR = os.path.join(APP_DIR, "logos")
IMAGES_DIR = os.path.join(APP_DIR, "images")
FOOTBALL_ICON_PATH = os.path.join(IMAGES_DIR, "football-icon.jpg")
APP_ICON_PATH = os.path.join(APP_DIR, "NFL-TCKR-icon.ico")
NFL_COM_LOGO_PATH = os.path.join(LOGO_DIR, "nfl-com-logo.png")
AUDIO_DIR = os.path.join(APP_DIR, "audio")
TD_MUSIC_PATH = os.path.join(AUDIO_DIR, "All 2025 NFL Touchdown Songs.mp3")  # source mashup
TD_CLIPS_DIR = os.path.join(AUDIO_DIR, "td")  # one MP3 per team (no seeking)
TD_TIMESTAMPS_PATH = os.path.join(AUDIO_DIR, "timestamps.txt")
TD_MUSIC_MS = 8000
TD_MUSIC_FADE_MS = 1000
TD_MUSIC_FULL_MS = TD_MUSIC_MS - TD_MUSIC_FADE_MS  # 7000 at full volume
_TD_MCI_ALIAS = "nfltd"  # winmm MCI alias for the current team clip

ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
ESPN_SUMMARY = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/summary"
ESPN_LEADERS = "https://site.api.espn.com/apis/site/v3/sports/football/nfl/leaders"
ESPN_STANDINGS = "https://site.api.espn.com/apis/v2/sports/football/nfl/standings"
ESPN_GAMECAST = "https://www.espn.com/nfl/game/_/gameId/{game_id}"
_SEASON_LEADERS_CACHE = {"data": None, "fetched_at": 0.0}
_SEASON_LEADERS_TTL_SEC = 15 * 60
_STANDINGS_CACHE = {"data": None, "fetched_at": 0.0}
_STANDINGS_TTL_SEC = 20 * 60
_STANDINGS_GROUP_AFC = 8
_STANDINGS_GROUP_NFC = 7
AUTO_HIDE_HIT_PX = 2
AUTO_HIDE_HOVER_MS = 2000
_LEADER_SHOW_OFF = "off"
_LEADER_SHOW_LIVE = "during_live"
_LEADER_SHOW_IDLE = "when_idle"
_LEADER_SHOW_MODES = (_LEADER_SHOW_OFF, _LEADER_SHOW_LIVE, _LEADER_SHOW_IDLE)
_LEADER_CATS = ("passing", "rushing", "receiving")
_LEADER_CAT_ESPN = {
    "passing": "passingYards",
    "rushing": "rushingYards",
    "receiving": "receivingYards",
}
_LEADER_CAT_LABEL = {
    "passing": "PASSING",
    "rushing": "RUSHING",
    "receiving": "RECEIVING",
}

QB_ROTATE_MS = 5000
QB_MIN_ATTEMPTS = 4  # proxy for "snaps" — ESPN boxscore has no snap count here
INTRO_HOLD_MS = 3000  # centered yellow title before the first scroll
SCORE_ALERT_HEADLINE_MS = 3000  # hold: all-caps type line
SCORE_ALERT_DETAIL_MS = 4000  # hold: play detail line
SCORE_ALERT_HOLD_MS = SCORE_ALERT_HEADLINE_MS + SCORE_ALERT_DETAIL_MS  # 7000
SCORE_ALERT_IN_MS = 600
SCORE_ALERT_OUT_MS = 400
TEST_ADVANCE_MS = 4500  # fake live slate clock / play tick (-test only)
REQUEST_TIMEOUT = 20
USER_AGENT = "NFL-TCKR/0.1 (+https://github.com/krypdoh/MLB-TCKR)"

# Division maps (nicknames) — Team Colors UI + standings Follow filter
AFC_DIVISIONS = [
    ("AFC East", ["Bills", "Dolphins", "Patriots", "Jets"]),
    ("AFC North", ["Ravens", "Bengals", "Browns", "Steelers"]),
    ("AFC South", ["Texans", "Colts", "Jaguars", "Titans"]),
    ("AFC West", ["Broncos", "Chiefs", "Raiders", "Chargers"]),
]
NFC_DIVISIONS = [
    ("NFC East", ["Cowboys", "Giants", "Eagles", "Commanders"]),
    ("NFC North", ["Bears", "Lions", "Packers", "Vikings"]),
    ("NFC South", ["Falcons", "Panthers", "Saints", "Buccaneers"]),
    ("NFC West", ["Cardinals", "Rams", "49ers", "Seahawks"]),
]
ALL_DIVISIONS = AFC_DIVISIONS + NFC_DIVISIONS


def _all_team_nicks():
    """All 32 nicknames in division order."""
    nicks = []
    for _label, teams in ALL_DIVISIONS:
        nicks.extend(teams)
    return nicks


_NICK_TO_DIVISION = {
    nick: label for label, nicks in ALL_DIVISIONS for nick in nicks
}

# Console fetch diagnostics. Default ON; set NFL_TCKR_DEBUG=0 to silence.
# Mirrors MLB-TCKR's MLB_TCKR_VERBOSE / MLB_TCKR_DEBUG env style.
_NFL_DEBUG = os.environ.get("NFL_TCKR_DEBUG", "1").strip().lower() not in (
    "0", "false", "no", "off",
)

# Scroll judder profiler. Default OFF; enable with:  python NFL-TCKR.py --debug
# Or NFL_TCKR_SCROLL_DEBUG=1. NFL_TCKR_SCROLL_DEBUG=0 forces off.
SCROLL_DEBUG = False
_cli_debug = "--debug" in sys.argv
_cli_faststart = "--faststart" in sys.argv
_cli_test = "-test" in sys.argv or "--test" in sys.argv
sys.argv = [
    a for a in sys.argv
    if a not in ("--debug", "--faststart", "-test", "--test")
]
_env_scroll = os.environ.get("NFL_TCKR_SCROLL_DEBUG", "").strip().lower()
if _env_scroll in ("0", "false", "no", "off"):
    _NFL_SCROLL_DEBUG = False
elif _cli_debug or _env_scroll in ("1", "true", "yes", "on") or SCROLL_DEBUG:
    _NFL_SCROLL_DEBUG = True
else:
    _NFL_SCROLL_DEBUG = False


def _dbg(msg):
    if not _NFL_DEBUG:
        return
    try:
        print(f"[DEBUG] {msg}", flush=True)
    except UnicodeEncodeError:
        print(
            f"[DEBUG] {msg}".encode("ascii", "replace").decode("ascii"),
            flush=True,
        )


def _scroll_dbg(msg):
    if not _NFL_SCROLL_DEBUG:
        return
    try:
        print(f"[SCROLL] {msg}", flush=True)
    except UnicodeEncodeError:
        print(
            f"[SCROLL] {msg}".encode("ascii", "replace").decode("ascii"),
            flush=True,
        )


def _gui_timed(name, min_ms=3.0):
    """Record how long a GUI-thread method ran, for the scroll hitch log."""

    def deco(fn):
        def wrap(self, *args, **kwargs):
            t0 = time.perf_counter()
            try:
                return fn(self, *args, **kwargs)
            finally:
                note = getattr(self, "_note_gui_work", None)
                if note is not None:
                    note(name, t0, min_ms=min_ms)

        return wrap

    return deco


def _scroll_dbg_stats(vals):
    """Return (min, avg, max, jitter, stdev) or Nones if empty."""
    if not vals:
        return None, None, None, None, None
    n = len(vals)
    mn = min(vals)
    mx = max(vals)
    avg = sum(vals) / n
    jitter = mx - mn
    if n < 2:
        return mn, avg, mx, jitter, 0.0
    var = sum((v - avg) ** 2 for v in vals) / (n - 1)
    return mn, avg, mx, jitter, math.sqrt(var)

# Nickname → primary / secondary / tertiary hex (NFL team color guide)
# Two-color teams get tertiary padded with #FFFFFF for the Tertiary slot.
NFL_TEAM_COLORS = {
    "Cardinals":   ["#97233F", "#000000", "#FFFFFF"],
    "Falcons":     ["#A71930", "#000000", "#A5ACAF"],
    "Ravens":      ["#241773", "#000000", "#9E7C0C"],
    "Bills":       ["#00338D", "#C60C30", "#FFFFFF"],
    "Panthers":    ["#0085CA", "#101820", "#BFC0BF"],
    "Bears":       ["#0B162A", "#C83803", "#FFFFFF"],
    "Bengals":     ["#FB4F14", "#000000", "#FFFFFF"],
    "Browns":      ["#311D00", "#FF3C00", "#FFFFFF"],
    "Cowboys":     ["#003594", "#869397", "#FFFFFF"],
    "Broncos":     ["#FB4F14", "#002244", "#FFFFFF"],
    "Lions":       ["#0076B6", "#B0B7BC", "#000000"],
    "Packers":     ["#203731", "#FFB612", "#FFFFFF"],
    "Texans":      ["#03202F", "#A71930", "#FFFFFF"],
    "Colts":       ["#002C5F", "#FFFFFF", "#FFFFFF"],
    "Jaguars":     ["#006778", "#101820", "#D7A22A"],
    "Chiefs":      ["#E31837", "#FFB81C", "#FFFFFF"],
    "Raiders":     ["#A5ACAF", "#000000", "#FFFFFF"],
    "Chargers":    ["#0080C6", "#FFC20E", "#FFFFFF"],
    "Rams":        ["#003594", "#FFA300", "#FFFFFF"],
    "Dolphins":    ["#008E97", "#FC4C02", "#FFFFFF"],
    "Vikings":     ["#4F2683", "#FFC62F", "#FFFFFF"],
    "Patriots":    ["#002244", "#C60C30", "#B0B7BC"],
    "Saints":      ["#D3BC8D", "#101820", "#FFFFFF"],
    "Giants":      ["#0B2265", "#A71930", "#FFFFFF"],
    "Jets":        ["#125740", "#FFFFFF", "#000000"],
    "Eagles":      ["#004C54", "#A5ACAF", "#000000"],
    "Steelers":    ["#101820", "#FFB612", "#FFFFFF"],
    "49ers":       ["#AA0000", "#B3995D", "#FFFFFF"],
    "Seahawks":    ["#002244", "#69BE28", "#A5ACAF"],
    "Buccaneers":  ["#D50A0A", "#34302B", "#FF7900"],
    "Titans":      ["#0C2340", "#4B92DB", "#C8102E"],
    "Commanders":  ["#5A1414", "#FFB612", "#FFFFFF"],
}

# Local logo filenames under logos/
NFL_LOGO_FILES = {
    "Cardinals":  "arizona-cardinals-logo.png",
    "Falcons":    "atlanta-falcons-logo.png",
    "Ravens":     "baltimore-ravens-logo.png",
    "Bills":      "buffalo-bills-logo.png",
    "Panthers":   "carolina-panthers-logo.png",
    "Bears":      "chicago-bears-logo.png",
    "Bengals":    "cincinnati-bengals-logo.png",
    "Browns":     "cleveland-browns-logo.png",
    "Cowboys":    "dallas-cowboys-logo.png",
    "Broncos":    "denver-broncos-logo.png",
    "Lions":      "detroit-lions-logo.png",
    "Packers":    "green-bay-packers-logo.png",
    "Texans":     "houston-texans-logo.png",
    "Colts":      "indianapolis-colts-logo.png",
    "Jaguars":    "jacksonville-jaguars-logo.png",
    "Chiefs":     "kansas-city-chiefs-logo.png",
    "Raiders":    "oakland-raiders-logo.png",
    "Chargers":   "los-angeles-chargers-logo.png",
    "Rams":       "los-angeles-rams-logo.png",
    "Dolphins":   "miami-dolphins-logo.png",
    "Vikings":    "minnesota-vikings-logo.png",
    "Patriots":   "new-england-patriots-logo.png",
    "Saints":     "new-orleans-saints-logo.png",
    "Giants":     "new-york-giants-logo.png",
    "Jets":       "new-york-jets-logo-2024.png",
    "Eagles":     "philadelphia-eagles-logo.png",
    "Steelers":   "pittsburgh-steelers-logo.png",
    "49ers":      "san-francisco-49ers-logo.png",
    "Seahawks":   "seattle-seahawks-logo.png",
    "Buccaneers": "tampa-bay-buccaneers-logo.png",
    "Titans":     "tennessee-titans-logo.png",
    "Commanders": "washington-commanders-logo.png",
}

NFL_CITY_ABBR = {
    "Cardinals": "ARI", "Falcons": "ATL", "Ravens": "BAL", "Bills": "BUF",
    "Panthers": "CAR", "Bears": "CHI", "Bengals": "CIN", "Browns": "CLE",
    "Cowboys": "DAL", "Broncos": "DEN", "Lions": "DET", "Packers": "GB",
    "Texans": "HOU", "Colts": "IND", "Jaguars": "JAX", "Chiefs": "KC",
    "Raiders": "LV", "Chargers": "LAC", "Rams": "LAR", "Dolphins": "MIA",
    "Vikings": "MIN", "Patriots": "NE", "Saints": "NO", "Giants": "NYG",
    "Jets": "NYJ", "Eagles": "PHI", "Steelers": "PIT", "49ers": "SF",
    "Seahawks": "SEA", "Buccaneers": "TB", "Titans": "TEN", "Commanders": "WSH",
}

_LOGO_CACHE = {}
_LOGO_INK_CACHE = {}
_FOOTBALL_CACHE = {}
_IMAGE_CACHE_LOCK = threading.Lock()
_FINAL_SUMMARY_CACHE = {}
# Parsed final games. Rebuilt only when a game first flips to post (QB lines).
_FINAL_PARSED_CACHE = {}
_FINAL_SUMMARY_LOCK = threading.Lock()
# Fields a caught-up play step restores to the live scoreboard situation.
_PLAY_SNAP_KEYS = (
    "status_detail", "down_distance", "ball_on", "last_play",
    "possession_id", "is_red_zone", "is_fourth_down",
    "away_score", "home_score",
)
# Summary enrichment the scoreboard-first partial does not carry. Keep the
# prior values so a 5s poll does not blank QB / drive rows and rebuild the card.
_SUMMARY_CARRY_KEYS = (
    "away_qbs", "home_qbs", "drive_summary", "drive_plays",
    "scoring_plays", "play_list_complete", "away_post", "home_post",
)
# Scoreboard-first partials often blank situation while the summary still has
# it (or the reverse at quarter breaks). Carry like QB fields, then normalize
# dead-ball breaks so possession / down do not flip across the same poll.
_SITUATION_CARRY_KEYS = (
    "down_distance", "ball_on", "possession_id",
    "is_red_zone", "is_fourth_down",
    "last_play", "last_play_id",
)
# No live games: poll the scoreboard slowly. Near kickoff, keep the normal interval.
_IDLE_POLL_SECONDS = 60
_KICKOFF_SOON_SECONDS = 10 * 60
_SETTINGS_CACHE = None
_SETTINGS_LOCK = threading.Lock()


def _ensure_appdata():
    if not os.path.isdir(APPDATA_DIR):
        os.makedirs(APPDATA_DIR, exist_ok=True)


_GENERIC_TICKER_FONTS = frozenset({
    "arial", "arial black", "segoe ui", "tahoma", "calibri", "verdana",
    "ms shell dlg", "ms shell dlg 2", "sans-serif", "sans serif",
})

def get_settings():
    global _SETTINGS_CACHE
    with _SETTINGS_LOCK:
        if _SETTINGS_CACHE is not None:
            return _SETTINGS_CACHE
    defaults = {
        "speed": 10,
        "update_interval": 5,
        "ticker_height": 64,
        "game_spacing_percent": 100,  # 100% ≈ 1.8× ticker height between cards
        "font": "Ozone",
        "font_scale_percent": 160,
        "player_info_font": "Gotham Black",  # Match MLB-TCKR player/stat text
        "player_font_scale_percent": 75,  # Match MLB-TCKR default
        "show_team_cities": True,
        "show_city_only": False,
        "use_city_abbreviations": False,
        "include_final_games": True,
        "include_postgame_stats": True,
        "postgame_font": "Subway Ticker",
        "include_scheduled_games": True,
        "live_games_only": False,
        # League leaders (weekly from scoreboard; season from ESPN leaders API)
        "weekly_leaders_mode": _LEADER_SHOW_OFF,
        "weekly_leaders_top_n": 3,
        "weekly_leaders_passing": True,
        "weekly_leaders_rushing": True,
        "weekly_leaders_receiving": True,
        "season_leaders_mode": _LEADER_SHOW_OFF,
        "season_leaders_top_n": 3,
        "season_leaders_passing": True,
        "season_leaders_rushing": True,
        "season_leaders_receiving": True,
        "show_last_play": False,
        "show_drive_summary": True,
        "show_qb_stats": True,
        "show_ball_on": True,
        "show_possession": True,
        "led_background": True,
        "background_opacity": 230,
        "content_opacity": 255,  # scores / logos / strip (MLB-TCKR pattern)
        "glow_team_names": True,  # soft glow behind team names (team color)
        "glow_all": False,  # glow behind all content; logos use faint white
        "monitor_index": 0,
        "monitor_indexes": [0],
        "display_mode": "single",  # single | clone | span
        "team_name_color_slot": 0,
        "team_colors": {
            "Bills": 1,
            "Patriots": 1,
            "Browns": 1,
            "Steelers": 1,
            "Bears": 1,
            "Packers": 1,
            "Texans": 1,
            "Titans": 1,
            "Seahawks": 1,
        },
        "docked": True,  # AppBar desktop reservation (False = floating always-on-top)
        "follow_teams": [],  # nicknames; F cycles Follow games and pauses
        "follow_alerts_only": True,  # scoring banners only for Follow teams
        "follow_score_toasts": False,  # Windows tray toast when a Follow team scores
        "big_play_alerts": True,  # turnover / 4th down / 20+ banners for Follow teams
        "play_td_music": False,  # play team's TD song clip on touchdowns
        "td_music_volume": 100,  # 0–100, MCI and Qt TD playback
        "td_sound_files": {},  # nick → custom mp3/wav; missing uses audio/td/{Nick}.mp3
        "dock_screen_name": "",  # QScreen.name() of the bar's monitor
        "dock_screen_geometry": {},  # {x,y,width,height} if the name is gone
        "standings_when_idle": True,  # division standings cards when no live games
        "auto_hide_empty": True,  # roll up when no game cards; hover 2s restores
        "fullscreen_override_exes": [],  # EXE basenames that never hide the ticker
        "use_proxy": False,
        "proxy": "",
        "use_cert": False,
        "cert_file": "",
    }
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            defaults.update(saved)
        except Exception:
            pass
    saved_font = str(defaults.get("font") or "").strip()
    if saved_font.lower() in _GENERIC_TICKER_FONTS:
        defaults["font"] = "Ozone"
    _normalize_display_settings(defaults)
    _normalize_leaders_settings(defaults)
    _normalize_follow_settings(defaults)
    _normalize_sound_settings(defaults)
    with _SETTINGS_LOCK:
        _SETTINGS_CACHE = defaults
        return _SETTINGS_CACHE


def _normalize_follow_settings(settings):
    """Migrate legacy follow_team string → follow_teams list; clamp toggles."""
    teams = settings.get("follow_teams")
    if not isinstance(teams, (list, tuple)):
        teams = []
    cleaned = []
    seen = set()
    for nick in teams:
        n = str(nick or "").strip()
        if not n or n in seen or n not in NFL_TEAM_COLORS:
            continue
        seen.add(n)
        cleaned.append(n)
    legacy = str(settings.get("follow_team") or "").strip()
    if legacy and legacy in NFL_TEAM_COLORS and legacy not in seen:
        cleaned.insert(0, legacy)
    settings["follow_teams"] = cleaned
    settings["follow_team"] = cleaned[0] if cleaned else ""
    for key, default in (
        ("follow_alerts_only", True),
        ("follow_score_toasts", False),
        ("big_play_alerts", True),
        ("standings_when_idle", True),
        ("auto_hide_empty", True),
    ):
        settings[key] = bool(settings.get(key, default))
    return settings


def _normalize_sound_settings(settings):
    """Clamp TD volume and keep custom clip paths for known team nicks."""
    settings["play_td_music"] = bool(settings.get("play_td_music", False))
    try:
        volume = int(settings.get("td_music_volume", 100))
    except (TypeError, ValueError):
        volume = 100
    settings["td_music_volume"] = max(0, min(100, volume))
    raw = settings.get("td_sound_files")
    cleaned = {}
    if isinstance(raw, dict):
        known = {nick.lower(): nick for nick in NFL_TEAM_COLORS}
        for key, path in raw.items():
            nick = known.get(str(key or "").strip().lower())
            path = str(path or "").strip()
            if nick and path:
                cleaned[nick] = path
    settings["td_sound_files"] = cleaned
    return settings


def _td_music_volume_pct(settings=None):
    settings = settings or get_settings()
    try:
        volume = int(settings.get("td_music_volume", 100))
    except (TypeError, ValueError):
        volume = 100
    return max(0, min(100, volume))


def _follow_nicks(settings=None):
    settings = settings or get_settings()
    _normalize_follow_settings(settings)
    return list(settings.get("follow_teams") or [])


def _nick_matches(a, b):
    return (a or "").strip().lower() == (b or "").strip().lower()


def _game_team_nicks(game):
    return (
        get_team_nickname(game.get("away_name") or ""),
        get_team_nickname(game.get("home_name") or ""),
    )


def _game_involves_follow(game, nicks):
    if not nicks:
        return False
    want = {n.lower() for n in nicks}
    for nick in _game_team_nicks(game):
        if nick and nick.lower() in want:
            return True
    return False


def _division_for_nick(nick):
    return _NICK_TO_DIVISION.get((nick or "").strip(), "")


def _normalize_display_settings(settings):
    """Migrate monitor_index ↔ monitor_indexes and clamp display_mode."""
    mode = str(settings.get("display_mode") or "single").strip().lower()
    if mode not in ("single", "clone", "span"):
        mode = "single"
    settings["display_mode"] = mode

    indexes = settings.get("monitor_indexes")
    if not isinstance(indexes, (list, tuple)) or not indexes:
        legacy = settings.get("monitor_index", 0)
        try:
            indexes = [int(legacy)]
        except (TypeError, ValueError):
            indexes = [0]
    cleaned = []
    seen = set()
    for raw in indexes:
        try:
            idx = int(raw)
        except (TypeError, ValueError):
            continue
        if idx < 0 or idx in seen:
            continue
        seen.add(idx)
        cleaned.append(idx)
    if not cleaned:
        cleaned = [0]
    if mode == "single":
        cleaned = [cleaned[0]]
    settings["monitor_indexes"] = cleaned
    settings["monitor_index"] = cleaned[0]
    settings["dock_screen_name"] = str(settings.get("dock_screen_name") or "").strip()
    geo = settings.get("dock_screen_geometry")
    if isinstance(geo, (list, tuple)) and len(geo) >= 4:
        geo = {"x": geo[0], "y": geo[1], "width": geo[2], "height": geo[3]}
    cleaned_geo = {}
    if isinstance(geo, dict):
        try:
            cleaned_geo = {
                "x": int(geo.get("x")),
                "y": int(geo.get("y")),
                "width": int(geo.get("width")),
                "height": int(geo.get("height")),
            }
        except (TypeError, ValueError):
            cleaned_geo = {}
    settings["dock_screen_geometry"] = cleaned_geo
    return settings


def _dock_screen_was_saved(settings):
    if str(settings.get("dock_screen_name") or "").strip():
        return True
    geo = settings.get("dock_screen_geometry") or {}
    return isinstance(geo, dict) and all(
        k in geo for k in ("x", "y", "width", "height")
    )


def _screen_geometry_dict(screen):
    geo = screen.geometry()
    return {
        "x": int(geo.x()),
        "y": int(geo.y()),
        "width": int(geo.width()),
        "height": int(geo.height()),
    }


def _screen_matches_saved_geometry(screen, settings):
    geo = settings.get("dock_screen_geometry") or {}
    if not isinstance(geo, dict) or not geo:
        return False
    try:
        current = _screen_geometry_dict(screen)
    except Exception:
        return False
    return all(int(current[k]) == int(geo[k]) for k in ("x", "y", "width", "height"))


def _find_saved_dock_screen(settings):
    """Match the saved QScreen name, then geometry. None if that monitor is gone."""
    screens = list(QtWidgets.QApplication.screens() or [])
    if not screens:
        return None
    name = str(settings.get("dock_screen_name") or "").strip().lower()
    if name:
        for screen in screens:
            if (screen.name() or "").strip().lower() == name:
                return screen
    for screen in screens:
        if _screen_matches_saved_geometry(screen, settings):
            return screen
    return None


def _screen_label(screen, index):
    """Human-readable label for a QScreen in settings UI."""
    geo = screen.geometry()
    name = (screen.name() or "").strip() or f"Display {index + 1}"
    primary = QtWidgets.QApplication.primaryScreen()
    tag = " — primary" if primary is not None and screen is primary else ""
    return f"{name} — {geo.width()}×{geo.height()}{tag}"


def _normalize_leaders_settings(settings):
    """Clamp leader show modes, top-N, and category toggles."""
    for prefix in ("weekly_leaders", "season_leaders"):
        mode = str(settings.get(f"{prefix}_mode") or _LEADER_SHOW_OFF).strip().lower()
        if mode not in _LEADER_SHOW_MODES:
            # Accept a few aliases from older drafts / hand edits
            if mode in ("none", "never", "hide", "disabled"):
                mode = _LEADER_SHOW_OFF
            elif mode in ("live", "during", "with_live"):
                mode = _LEADER_SHOW_LIVE
            elif mode in ("idle", "no_live", "when_idle_games", "between"):
                mode = _LEADER_SHOW_IDLE
            else:
                mode = _LEADER_SHOW_OFF
        settings[f"{prefix}_mode"] = mode
        try:
            n = int(settings.get(f"{prefix}_top_n", 3))
        except (TypeError, ValueError):
            n = 3
        settings[f"{prefix}_top_n"] = max(1, min(5, n))
        for cat in _LEADER_CATS:
            key = f"{prefix}_{cat}"
            settings[key] = bool(settings.get(key, True))
    return settings


def resolve_display_plan(settings, prefer_saved_screen=False):
    """Return ordered [(screen, index, is_primary_bar), ...] for placement.

    Screens are ordered left-to-right (then top-to-bottom) for span continuity.
    The first entry hosts the primary NFLTicker bar; the rest are mirrors.

    prefer_saved_screen: single-display startup uses dock_screen_name (then
    geometry) when that monitor is still connected, instead of a stale index.
    """
    settings = _normalize_display_settings(dict(settings))
    screens = list(QtWidgets.QApplication.screens() or [])
    if not screens:
        primary = QtWidgets.QApplication.primaryScreen()
        if primary is None:
            return []
        return [(primary, 0, True)]

    wanted = list(settings.get("monitor_indexes") or [0])
    mode = settings.get("display_mode", "single")
    picked = []
    for idx in wanted:
        if 0 <= idx < len(screens):
            picked.append((screens[idx], idx))
    if not picked:
        picked = [(screens[0], 0)]
    if mode == "single":
        picked = [picked[0]]
        if prefer_saved_screen:
            saved = _find_saved_dock_screen(settings)
            if saved is not None:
                idx = 0
                for i, screen in enumerate(screens):
                    if screen is saved:
                        idx = i
                        break
                picked = [(saved, idx)]

    picked.sort(key=lambda item: (item[0].geometry().x(), item[0].geometry().y(), item[1]))
    plan = []
    for i, (screen, idx) in enumerate(picked):
        plan.append((screen, idx, i == 0))
    return plan


def save_settings(settings):
    global _SETTINGS_CACHE
    _ensure_appdata()
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except Exception as e:
        print(f"[SETTINGS] save failed: {e}")
    with _SETTINGS_LOCK:
        _SETTINGS_CACHE = settings


def normalize_proxy_url(proxy_value):
    """Ensure proxy URL has a scheme prefix (http:// added if missing)."""
    if not proxy_value:
        return ""
    proxy_value = str(proxy_value).strip()
    if not proxy_value:
        return ""
    if not proxy_value.lower().startswith(("http://", "https://")):
        proxy_value = f"http://{proxy_value}"
    return proxy_value


_SYSTEM_CA_BUNDLE_PATH = ""


def _build_system_ca_bundle():
    """Merge certifi with Windows CA/ROOT stores for corporate SSL inspection."""
    global _SYSTEM_CA_BUNDLE_PATH
    if _SYSTEM_CA_BUNDLE_PATH and os.path.isfile(_SYSTEM_CA_BUNDLE_PATH):
        return _SYSTEM_CA_BUNDLE_PATH
    try:
        import base64
        import ssl
        import certifi

        with open(certifi.where(), "rb") as fh:
            bundle = fh.read()
        added = 0
        if sys.platform == "win32":
            for store in ("CA", "ROOT"):
                try:
                    for cert_bytes, encoding, _trust in ssl.enum_certificates(store):
                        if isinstance(cert_bytes, bytes) and encoding == "x509_asn":
                            pem = (
                                b"-----BEGIN CERTIFICATE-----\n"
                                + base64.encodebytes(cert_bytes)
                                + b"-----END CERTIFICATE-----\n"
                            )
                            bundle += pem
                            added += 1
                except Exception:
                    pass
        os.makedirs(APPDATA_DIR, exist_ok=True)
        dest = os.path.join(APPDATA_DIR, "system_ca_bundle.pem")
        with open(dest, "wb") as fh:
            fh.write(bundle)
        _SYSTEM_CA_BUNDLE_PATH = dest
        print(f"[SSL] System CA bundle built: {added} system root(s) → {dest}")
        return dest
    except Exception as exc:
        print(f"[SSL] Could not build system CA bundle: {exc}")
        return ""


def apply_proxy_settings():
    """Push proxy/cert into env so requests (and ESPN fetches) pick them up."""
    settings = get_settings()
    proxy_value = normalize_proxy_url(settings.get("proxy", ""))
    if settings.get("use_proxy") and proxy_value:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ[key] = proxy_value
        print(f"[PROXY] Enabled: {proxy_value}")
    else:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ.pop(key, None)

    cert_file = settings.get("cert_file", "") or ""
    if settings.get("use_cert") and cert_file and os.path.isfile(cert_file):
        os.environ["REQUESTS_CA_BUNDLE"] = cert_file
        os.environ["SSL_CERT_FILE"] = cert_file
        print(f"[PROXY] Certificate: {cert_file}")
        return

    if settings.get("use_proxy") and proxy_value:
        sys_bundle = _build_system_ca_bundle()
        if sys_bundle:
            os.environ["REQUESTS_CA_BUNDLE"] = sys_bundle
            os.environ["SSL_CERT_FILE"] = sys_bundle
            print(f"[PROXY] Using system CA bundle: {sys_bundle}")
            return

    local = os.environ.get("LOCALAPPDATA", "")
    appdata_cacert = (
        os.path.join(local, "NFL-TCKR", "certifi", "cacert.pem") if local else ""
    )
    if appdata_cacert and os.path.isfile(appdata_cacert):
        os.environ["REQUESTS_CA_BUNDLE"] = appdata_cacert
        os.environ["SSL_CERT_FILE"] = appdata_cacert
    elif getattr(sys, "_MEIPASS", None):
        meipass_cacert = os.path.join(sys._MEIPASS, "certifi", "cacert.pem")
        if os.path.isfile(meipass_cacert):
            os.environ["REQUESTS_CA_BUNDLE"] = meipass_cacert
            os.environ["SSL_CERT_FILE"] = meipass_cacert
    else:
        os.environ.pop("REQUESTS_CA_BUNDLE", None)


def _request_proxies():
    """requests proxies dict, or None when proxy is off."""
    settings = get_settings()
    url = normalize_proxy_url(settings.get("proxy", ""))
    if settings.get("use_proxy") and url:
        return {"http": url, "https": url}
    return None


# ---------------------------------------------------------------------------
# Team helpers
# ---------------------------------------------------------------------------
def get_team_nickname(full_name):
    if not full_name:
        return ""
    for nick in NFL_TEAM_COLORS:
        if full_name.endswith(nick):
            return nick
    return full_name.split()[-1]


def get_team_city(full_name):
    nick = get_team_nickname(full_name)
    if full_name.endswith(nick):
        city = full_name[: -len(nick)].strip()
        return city or full_name
    parts = full_name.split()
    return " ".join(parts[:-1]) if len(parts) > 1 else full_name


def get_team_color(full_name, settings=None):
    """Return display color for a team name.

    Priority (matches MLB-TCKR):
      1. Per-team override from Team Colors tab (hex string or slot int 0/1/2)
      2. Global team_name_color_slot (0=primary, 1=secondary, 2=tertiary)
    """
    settings = settings or get_settings()
    nick = get_team_nickname(full_name)
    custom_colors = settings.get("team_colors", {})
    palette = NFL_TEAM_COLORS.get(nick, ["#FFFFFF", "#CCCCCC", "#888888"])

    if nick in custom_colors:
        val = custom_colors[nick]
        if isinstance(val, int):
            if 0 <= val < len(palette):
                return palette[val]
        elif isinstance(val, str) and val.startswith("#"):
            return val
        elif isinstance(val, str) and val:
            return val if val.startswith("#") else f"#{val}"

    slot = int(settings.get("team_name_color_slot", 0) or 0)
    if 0 <= slot < len(palette):
        return palette[slot]
    return palette[0]


def display_team_name(full_name, settings):
    nick = get_team_nickname(full_name)
    if settings.get("use_city_abbreviations", False):
        return NFL_CITY_ABBR.get(nick, nick)
    if settings.get("show_city_only", False):
        return get_team_city(full_name)
    if settings.get("show_team_cities", False):
        return full_name
    return nick


def _blank_image(w, h):
    img = QtGui.QImage(
        max(1, int(w)), max(1, int(h)), QtGui.QImage.Format_ARGB32_Premultiplied,
    )
    img.fill(0)
    return img


def get_team_logo(full_name, size=40):
    key = (full_name, size)
    with _IMAGE_CACHE_LOCK:
        cached = _LOGO_CACHE.get(key)
        if cached is not None:
            return cached
        nick = get_team_nickname(full_name)
        fname = NFL_LOGO_FILES.get(nick)
        path = os.path.join(LOGO_DIR, fname) if fname else None
        img = QtGui.QImage()
        if path and os.path.isfile(path):
            img = QtGui.QImage(path)
            if not img.isNull():
                img = img.scaled(size, size, QtCore.Qt.KeepAspectRatio,
                                 QtCore.Qt.SmoothTransformation)
        if img.isNull():
            img = _blank_image(size, size)
            p = QtGui.QPainter(img)
            color = QtGui.QColor(get_team_color(full_name))
            p.fillRect(0, 0, size, size, color)
            p.setPen(QtGui.QColor("#FFFFFF"))
            p.drawText(img.rect(), QtCore.Qt.AlignCenter, (nick or "?")[:3].upper())
            p.end()
        _LOGO_CACHE[key] = img
        _LOGO_INK_CACHE[key] = _opaque_bounds(img)
        return img


def _opaque_bounds(img, alpha_min=24):
    """Inclusive pixel box of visible ink. Full image if nothing is opaque."""
    if img is None or img.isNull():
        return 0, 0, 0, 0
    w, h = img.width(), img.height()
    min_x, min_y = w, h
    max_x, max_y = -1, -1
    for y in range(h):
        for x in range(w):
            if img.pixelColor(x, y).alpha() >= alpha_min:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x < 0:
        return 0, 0, max(0, w - 1), max(0, h - 1)
    return min_x, min_y, max_x, max_y


def _logo_visual(img, cache_key=None):
    """left pad, right pad, top pad, bottom pad, ink width, ink height."""
    w = max(1, img.width()) if img is not None and not img.isNull() else 1
    hgt = max(1, img.height()) if img is not None and not img.isNull() else 1
    box = None
    if cache_key is not None:
        with _IMAGE_CACHE_LOCK:
            box = _LOGO_INK_CACHE.get(cache_key)
    if box is None:
        box = _opaque_bounds(img)
        if cache_key is not None:
            with _IMAGE_CACHE_LOCK:
                _LOGO_INK_CACHE[cache_key] = box
    left, top, right, bottom = box
    return (
        left,
        w - 1 - right,
        top,
        hgt - 1 - bottom,
        max(1, right - left + 1),
        max(1, bottom - top + 1),
    )


def _text_right_slack(fm, text, advance):
    """Empty px between the last glyph and the advance width."""
    br = fm.tightBoundingRect(text or "0")
    used = max(0, br.x() + br.width())
    return max(0, int(advance) - used)


def _text_left_slack(fm, text):
    """Empty px before the first glyph."""
    return max(0, fm.tightBoundingRect(text or "0").x())


def get_nfl_com_logo(height):
    """NFL shield from logos/nfl-com-logo.png, scaled to the ticker height."""
    key = ("nfl-com", int(height))
    with _IMAGE_CACHE_LOCK:
        cached = _LOGO_CACHE.get(key)
        if cached is not None:
            return cached
        img = QtGui.QImage()
        if os.path.isfile(NFL_COM_LOGO_PATH):
            img = QtGui.QImage(NFL_COM_LOGO_PATH)
            if not img.isNull():
                img = img.scaled(
                    int(height), int(height),
                    QtCore.Qt.KeepAspectRatio,
                    QtCore.Qt.SmoothTransformation,
                )
        if img.isNull():
            img = _blank_image(height, height)
            p = QtGui.QPainter(img)
            p.setPen(QtGui.QColor("#FFFFFF"))
            p.drawText(img.rect(), QtCore.Qt.AlignCenter, "NFL")
            p.end()
        _LOGO_CACHE[key] = img
        return img


def build_loop_marker_card(host):
    """Card at the start of each scroll loop: the NFL.com shield."""
    h = int(host.ticker_height)
    dpr = float(host.dpr)
    logo = get_nfl_com_logo(max(24, int(h * 0.88)))
    pad_x = max(12, int(h * 0.28))
    logo_w = logo.width()
    logo_h = logo.height()
    total_w = pad_x * 2 + logo_w
    image = QtGui.QImage(
        max(1, int(total_w * dpr)),
        max(1, int(h * dpr)),
        QtGui.QImage.Format_ARGB32_Premultiplied,
    )
    image.setDevicePixelRatio(dpr)
    image.fill(0)
    painter = QtGui.QPainter(image)
    painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, True)
    painter.drawImage(pad_x, (h - logo_h) // 2, logo)
    painter.end()
    return image


def _icon_from_image_file(path):
    """Build a multi-size QIcon from a raster file Qt can decode (jpg/png/…)."""
    if not path or not os.path.isfile(path):
        return QtGui.QIcon()
    src = QtGui.QImage(path)
    if src.isNull():
        pm0 = QtGui.QPixmap(path)
        if pm0.isNull():
            return QtGui.QIcon()
        src = pm0.toImage()
    if src.isNull():
        return QtGui.QIcon()
    icon = QtGui.QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        pm = QtGui.QPixmap.fromImage(
            src.scaled(
                size,
                size,
                QtCore.Qt.KeepAspectRatio,
                QtCore.Qt.SmoothTransformation,
            )
        )
        if not pm.isNull():
            icon.addPixmap(pm)
    return icon


def load_app_icon():
    """App / window / tray icon from NFL-TCKR-icon.jpg (or .ico if Qt can paint it).

    PyQt5 often loads our .ico as a non-null QIcon with *empty* availableSizes,
    which draws nothing in the system tray. Prefer the .jpg for runtime UI;
    the .ico is still used as the Windows EXE resource via PyInstaller.
    """
    jpg = os.path.join(APP_DIR, "NFL-TCKR-icon.jpg")
    if os.path.isfile(jpg):
        icon = _icon_from_image_file(jpg)
        if not icon.isNull() and icon.availableSizes():
            return icon
    if os.path.isfile(APP_ICON_PATH):
        icon = _icon_from_image_file(APP_ICON_PATH)
        if not icon.isNull() and icon.availableSizes():
            return icon
        # Last resort: raw QIcon from .ico (may still have empty sizes).
        icon = QtGui.QIcon(APP_ICON_PATH)
        if not icon.isNull() and icon.availableSizes():
            return icon
    return QtGui.QIcon()


def get_football_icon(size=14):
    key = size
    with _IMAGE_CACHE_LOCK:
        cached = _FOOTBALL_CACHE.get(key)
        if cached is not None:
            return cached
        path = FOOTBALL_ICON_PATH
        if not os.path.isfile(path):
            alt = os.path.join(LOGO_DIR, "football-icon.jpg")
            path = alt if os.path.isfile(alt) else path
        img = QtGui.QImage()
        if os.path.isfile(path):
            img = QtGui.QImage(path)
            if not img.isNull():
                img = img.scaled(size, size, QtCore.Qt.KeepAspectRatio,
                                 QtCore.Qt.SmoothTransformation)
        if img.isNull():
            img = _blank_image(size, size)
            p = QtGui.QPainter(img)
            p.setRenderHint(QtGui.QPainter.Antialiasing)
            p.setBrush(QtGui.QColor("#8B4513"))
            p.setPen(QtGui.QColor("#D2B48C"))
            p.drawEllipse(1, 1, size - 2, size - 2)
            p.end()
        _FOOTBALL_CACHE[key] = img
        return img


_RESOLVED_FONTS = {}
_SYSTEM_FONT_FAMILIES = None
_BUNDLED_FONT_FAMILIES = {}  # family name -> source filename


def _font_search_dirs():
    """Folders that may hold ticker .ttf/.otf files (dev tree, onefile extract, AppData)."""
    dirs = []

    def add(path):
        if path and path not in dirs:
            dirs.append(path)

    add(os.path.join(APP_DIR, "fonts"))
    add(APP_DIR)
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        add(os.path.join(exe_dir, "fonts"))
        add(exe_dir)
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            add(os.path.join(meipass, "fonts"))
            add(meipass)
    else:
        add(os.path.join(REPO_ROOT, "fonts"))
        add(os.path.join(REPO_ROOT, "docs"))
    add(os.path.join(APPDATA_DIR, "fonts"))
    add(APPDATA_DIR)
    return dirs


def _bundled_file_hint(requested):
    """Filename in fonts/ whose stem matches requested, if any."""
    best = None
    best_score = 0
    for path in _bundled_font_files():
        stem = os.path.splitext(os.path.basename(path))[0].replace("-", " ").replace("_", " ")
        score = _font_name_score(requested, stem)
        if score > best_score:
            best_score = score
            best = os.path.basename(path)
            if score == 2:
                break
    return best


def _bundled_font_files():
    """ttf/otf files shipped in the project fonts folder (or the frozen extract)."""
    seen = set()
    for folder in _font_search_dirs():
        if not os.path.isdir(folder):
            continue
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if not name.lower().endswith((".ttf", ".otf", ".ttc")):
                continue
            path = os.path.join(folder, name)
            key = os.path.normcase(os.path.abspath(path))
            if key in seen or not os.path.isfile(path):
                continue
            seen.add(key)
            yield path


def register_all_font_files():
    """Register every bundled .ttf/.otf with Qt. Call after QApplication exists."""
    global _BUNDLED_FONT_FAMILIES, _SYSTEM_FONT_FAMILIES
    if _SYSTEM_FONT_FAMILIES is None:
        _SYSTEM_FONT_FAMILIES = set(QtGui.QFontDatabase().families())
    registered = 0
    for path in _bundled_font_files():
        fid = QtGui.QFontDatabase.addApplicationFont(path)
        if fid < 0:
            print(f"[FONT] failed to register {os.path.basename(path)}", flush=True)
            continue
        registered += 1
        for fam in QtGui.QFontDatabase.applicationFontFamilies(fid) or []:
            if fam not in _BUNDLED_FONT_FAMILIES:
                _BUNDLED_FONT_FAMILIES[fam] = os.path.basename(path)
                print(f"[FONT] Registered '{fam}' from {os.path.basename(path)}", flush=True)
    print(
        f"[NFL-TCKR] bundled fonts: {registered} file(s) "
        f"({len(_BUNDLED_FONT_FAMILIES)} family name(s))",
        flush=True,
    )
    return registered


def _font_name_score(requested, family):
    """2 = exact family, 1 = same face with a weight suffix, 0 = no match."""
    req = " ".join((requested or "").split()).lower()
    fam = " ".join((family or "").split()).lower()
    if not req or not fam:
        return 0
    if fam == req:
        return 2
    if req.startswith(fam + " ") or fam.startswith(req + " "):
        return 1
    return 0


def _load_bundled_family(requested):
    """Register a fonts-folder file whose family matches requested. None if none."""
    best_fid = -1
    best_family = None
    best_score = (0, 0)
    req_tokens = (requested or "").lower().split()
    db = QtGui.QFontDatabase
    for path in _bundled_font_files():
        fid = db.addApplicationFont(path)
        if fid < 0:
            continue
        score = (0, 0)
        family = None
        stem = os.path.splitext(os.path.basename(path))[0].lower().replace("-", " ").replace("_", " ")
        for fam in db.applicationFontFamilies(fid) or []:
            name_score = _font_name_score(requested, fam)
            if name_score <= 0:
                continue
            extra = [t for t in req_tokens if t not in fam.lower().split()]
            bonus = sum(1 for t in extra if t in stem)
            cand = (name_score, bonus)
            if cand > score:
                score = cand
                family = fam
        if family and score > best_score:
            if best_fid >= 0:
                db.removeApplicationFont(best_fid)
            best_fid = fid
            best_family = family
            best_score = score
            if score[0] == 2:
                break
        else:
            db.removeApplicationFont(fid)
    return best_family


def _load_bundled_font_file(filename):
    """Register one fonts-folder file by basename. Returns (family, source)."""
    want = os.path.basename(filename or "").lower()
    if not want:
        return None, None
    db = QtGui.QFontDatabase
    for path in _bundled_font_files():
        if os.path.basename(path).lower() != want:
            continue
        fid = db.addApplicationFont(path)
        if fid < 0:
            return None, None
        families = db.applicationFontFamilies(fid) or []
        if not families:
            return None, None
        return families[0], f"fonts/{os.path.basename(path)}"
    return None, None


def resolve_font_family(requested, default="Arial Black"):
    """Installed family, then a match in fonts/, then default.

    Frozen (exe) prefers a fonts-folder face so the bundle looks the same
    on machines that do not have Ozone/Gotham installed.
    """
    requested = " ".join(str(requested or "").split())
    default = " ".join(str(default or "Arial Black").split()) or "Arial Black"
    key = (requested.lower(), default.lower())
    cached = _RESOLVED_FONTS.get(key)
    if cached:
        return cached[0]

    global _SYSTEM_FONT_FAMILIES
    if _SYSTEM_FONT_FAMILIES is None:
        # Captured once, before any fonts-folder file is registered.
        _SYSTEM_FONT_FAMILIES = set(QtGui.QFontDatabase().families())
    families = set(QtGui.QFontDatabase().families())
    frozen = bool(getattr(sys, "frozen", False))

    def _from_bundle(name):
        best = None
        best_score = 0
        for fam in _BUNDLED_FONT_FAMILIES:
            score = _font_name_score(name, fam)
            if score > best_score:
                best_score = score
                best = fam
        if best:
            return best
        return _load_bundled_family(name)

    def _pick(name, via_default):
        if not name:
            return None, None
        if frozen:
            loaded = _from_bundle(name)
            if loaded:
                families.add(loaded)
                src = _BUNDLED_FONT_FAMILIES.get(loaded, "")
                extra = f" fonts/{src}" if src else ""
                source = (
                    "default, fonts folder" if via_default else f"fonts folder{extra}"
                )
                return loaded, source
        if name in _SYSTEM_FONT_FAMILIES or name in families:
            if name in _SYSTEM_FONT_FAMILIES:
                source = "default, installed" if via_default else "installed"
            else:
                source = "default, fonts folder" if via_default else "fonts folder"
            hint = _bundled_file_hint(name)
            if source.endswith("installed") and hint:
                source = f"{source}; fonts/{hint} also present, not used"
            return name, source
        loaded = _load_bundled_family(name)
        if loaded:
            families.add(loaded)
            source = "default, fonts folder" if via_default else "fonts folder"
            return loaded, source
        return None, None

    family, source = _pick(requested, False)
    if not family:
        family, source = _pick(default, True)
    if not family:
        family, source = "Arial", "fallback"
    _RESOLVED_FONTS[key] = (family, source)
    return family


def font_resolve_source(requested, default="Arial Black"):
    """How resolve_font_family found the face: installed, fonts folder, or default."""
    resolve_font_family(requested, default)
    requested = " ".join(str(requested or "").split())
    default = " ".join(str(default or "Arial Black").split()) or "Arial Black"
    return _RESOLVED_FONTS[(requested.lower(), default.lower())][1]


def _font_debug_desc(font):
    info = QtGui.QFontInfo(font)
    style = (info.styleName() or "").strip()
    face = info.family()
    if style and style.lower() not in face.lower():
        face = f"{face} {style}"
    weight = "bold" if font.bold() else "regular"
    return f"{face} {font.pixelSize()}px {weight} (draws {info.family()})"


def _ticker_font_request(settings):
    """Ticker LED face: Ozone from fonts/, never leftover Arial from Settings.json."""
    requested = str(settings.get("font") or "").strip() or "Ozone"
    if requested.lower() in _GENERIC_TICKER_FONTS:
        return "Ozone"
    if _BUNDLED_FONT_FAMILIES:
        if any(_font_name_score(requested, fam) > 0 for fam in _BUNDLED_FONT_FAMILIES):
            return requested
        return "Ozone"
    return requested


def _postgame_font_request(settings):
    """Post-game stats face from Settings; generic leftovers fall back to Gotham Black."""
    requested = str(settings.get("postgame_font") or "").strip()
    if not requested:
        requested = str(settings.get("player_info_font") or "").strip() or "Gotham Black"
    if requested.lower() in _GENERIC_TICKER_FONTS:
        return "Gotham Black"
    return requested


def _bundled_font_face_names():
    bundled = sorted(_BUNDLED_FONT_FAMILIES.keys(), key=str.lower)
    faces = ["Ozone"] + [f for f in bundled if f.lower() != "ozone"]
    return faces or ["Ozone"]


def _fill_font_combo(combo, selected):
    for face in _bundled_font_face_names():
        combo.addItem(face)
    want = (selected or "").strip()
    idx = combo.findText(want) if want else -1
    if idx < 0 and want:
        combo.addItem(want)
        idx = combo.findText(want)
    combo.setCurrentIndex(max(0, idx))


def load_ticker_font():
    return resolve_font_family("Ozone", "Arial Black")


def load_player_font_family(fallback):
    """Player-stats face: installed Gotham Black, then fonts/, then fallback."""
    return resolve_font_family("Gotham Black", fallback)


def load_center_sans_family(player_family, ticker_family):
    """Heavy sans for the live down and play lines.

    Gotham Black when that family is installed (same resolve as the QB line).
    Otherwise the bundled Roboto Black face — the LED ticker font is not a
    stand-in for this block.
    """
    families = set(QtGui.QFontDatabase().families())
    gotham_ready = (
        "Gotham" in families
        or "Gotham Black" in families
        or (player_family and "Gotham" in player_family and player_family in families)
    )
    if gotham_ready:
        return _player_mixed_weight_family(player_family, ticker_family)
    for path in (
        os.path.join(REPO_ROOT, "fonts", "Roboto-Black.ttf"),
        os.path.join(APP_DIR, "fonts", "Roboto-Black.ttf"),
    ):
        if not os.path.isfile(path):
            continue
        fid = QtGui.QFontDatabase.addApplicationFont(path)
        if fid < 0:
            continue
        fams = QtGui.QFontDatabase.applicationFontFamilies(fid)
        if fams:
            return fams[0]
    return ticker_family


def _player_mixed_weight_family(player_family, fallback):
    """Base typeface for QB player-stats text (resolves to Gotham Black via heavy).

    Display-only families like 'Gotham Black' have no in-family style variants;
    map those to the base family so _qfont_weight_variant(..., 'heavy') can pick
    the Black sibling display face for both full-size and label-size fonts.
    """
    families = set(QtGui.QFontDatabase().families())
    # Separate ultra-weight faces → parent family with real Bold/Book styles
    base_map = {
        "Gotham Black": "Gotham",
        "Gotham Ultra": "Gotham",
        "Gotham Thin": "Gotham",
        "Gotham XLight": "Gotham",
    }
    mapped = base_map.get(player_family or "")
    if mapped and mapped in families:
        return mapped
    if player_family and player_family in families:
        return player_family
    return fallback


def _qfont_weight_variant(family, pixel_size, weight="regular"):
    """QFont at pixel_size: heavy / bold / regular faces.

    weight:
      - 'heavy' — Black/ExtraBold/Heavy (QB line: both full-size and labels);
        may use sibling display families like 'Gotham Black'
      - 'bold'  — SemiBold / Medium (legacy / non-QB); Bold only as fallback
      - 'regular' — Book/Regular (non-QB small text)

    Prefer QFontDatabase.font(family, style) — on Windows, QFont.setStyleName()
    often reports the style name but still renders the Book face. When a heavier
    face is missing, return the best available; callers may faux-bold via 1px
    double-draw if needed (QB line currently uses size, not weight, contrast).
    """
    db = QtGui.QFontDatabase()
    families = set(db.families())

    def _from_styles(fam, style_names):
        fam_styles = set(db.styles(fam) or [])
        for style in style_names:
            if style in fam_styles:
                font = db.font(fam, style, -1)
                font.setPixelSize(pixel_size)
                return font
        return None

    if weight == "heavy":
        # In-family heavy styles only — do not fall through to Bold here, or we
        # skip sibling display families like 'Gotham Black'.
        font = _from_styles(family, ("Black", "ExtraBold", "Heavy", "Ultra"))
        if font is not None:
            return font
        for suffix in (" Black", " ExtraBold", " Heavy", " Ultra"):
            cand = family + suffix
            if cand in families:
                font = _from_styles(cand, ("Regular", "Black", "Normal", "Book", "Bold"))
                if font is not None:
                    return font
        # No true heavy face — Bold then lighter; caller may faux-bold
        font = _from_styles(family, ("Bold", "Medium", "Book", "Regular", "Normal"))
        if font is not None:
            return font
    elif weight == "bold":
        # Labels: prefer SemiBold / Medium over full Bold when available
        font = _from_styles(
            family,
            ("SemiBold", "Semi Bold", "Medium", "Bold", "Book", "Regular", "Normal"),
        )
        if font is not None:
            return font
    else:
        font = _from_styles(family, ("Book", "Regular", "Normal", "Medium"))
        if font is not None:
            return font

    font = QtGui.QFont(family)
    font.setPixelSize(pixel_size)
    font.setBold(False)
    font.setWeight(QtGui.QFont.Normal)
    return font


def _needs_faux_bold(bold_font, regular_font):
    """True when bold_font is not actually heavier (single-weight / failed resolve).

    Sibling display families (e.g. Gotham Black vs Gotham Bold) often report
    misleading OS weight numbers; a different family name means a real heavy face.
    """
    bi = QtGui.QFontInfo(bold_font)
    ri = QtGui.QFontInfo(regular_font)
    if bi.family() != ri.family():
        return False
    return bi.weight() <= ri.weight()


# ---------------------------------------------------------------------------
# ESPN fetch
# ---------------------------------------------------------------------------
def _endpoint_label(url, params=None):
    """Short label for debug lines (not full URL spam)."""
    if "scoreboard" in url:
        label = "scoreboard"
    elif "summary" in url:
        label = "summary"
    elif "leaders" in url:
        label = "leaders"
    else:
        label = url.rsplit("/", 1)[-1] or url
    if params:
        bits = [f"{k}={v}" for k, v in params.items()]
        label = f"{label}?{'&'.join(bits)}"
    return label


def _abbrev_scoreboard(data):
    events = data.get("events") or []
    lines = [f"events={len(events)}"]
    for e in events[:20]:
        st = ((e.get("status") or {}).get("type") or {})
        state = st.get("state") or "?"
        detail = st.get("shortDetail") or st.get("description") or ""
        comp = (e.get("competitions") or [{}])[0]
        away = home = "?"
        ascore = hscore = "-"
        for c in comp.get("competitors") or []:
            abbr = (c.get("team") or {}).get("abbreviation") or "?"
            if c.get("homeAway") == "home":
                home, hscore = abbr, c.get("score") or "0"
            else:
                away, ascore = abbr, c.get("score") or "0"
        sit = comp.get("situation") or {}
        dd = sit.get("downDistanceText") or sit.get("shortDownDistanceText") or ""
        poss = sit.get("possessionText") or sit.get("possession") or ""
        lp = ""
        last = sit.get("lastPlay")
        if isinstance(last, dict):
            lp = (last.get("text") or "")[:40]
        elif isinstance(last, str):
            lp = last[:40]
        extra = []
        if dd:
            extra.append(dd)
        if poss:
            extra.append(f"ball@{poss}")
        if lp:
            extra.append(f"lp={lp!r}")
        extra_s = (" | " + "; ".join(extra)) if extra else ""
        lines.append(
            f"  {e.get('id')} {away}@{home} {ascore}-{hscore} {state}"
            f"{(' ' + detail) if detail and state != 'post' else ''}{extra_s}"
        )
    if len(events) > 20:
        lines.append(f"  ... +{len(events) - 20} more")
    return "\n".join(lines)


def _abbrev_summary(data, event_id=""):
    header = data.get("header") or {}
    comps = header.get("competitions") or [{}]
    st = ((comps[0].get("status") or {}).get("type") or {}) if comps else {}
    state = st.get("state") or "?"
    sit = (comps[0].get("situation") or {}) if comps else {}
    dd = sit.get("downDistanceText") or ""
    poss = sit.get("possessionText") or sit.get("possession") or ""
    lp = ""
    last = sit.get("lastPlay")
    if isinstance(last, dict):
        lp = (last.get("text") or "")[:50]
    players = (data.get("boxscore") or {}).get("players") or []
    qb_bits = []
    for block in players:
        abbr = (block.get("team") or {}).get("abbreviation") or "?"
        n_pass = 0
        for cat in block.get("statistics") or []:
            if (cat.get("name") or "").lower() == "passing":
                n_pass = len(cat.get("athletes") or [])
        qb_bits.append(f"{abbr}:{n_pass}")
    return (
        f"event={event_id or header.get('id') or '?'} state={state} "
        f"down={dd or '-'} ball={poss or '-'} "
        f"lp={lp!r} box_passers=[{', '.join(qb_bits) or 'none'}]"
    )


def _abbrev_game(g):
    """One-line parsed-game digest for console."""
    aq = [q.get("line", "") for q in (g.get("away_qbs") or [])]
    hq = [q.get("line", "") for q in (g.get("home_qbs") or [])]
    scope = "game" if g.get("state") in ("in", "post") else "season"
    lp = (g.get("last_play") or "")[:40]
    return (
        f"{g.get('game_id')} {g.get('away_abbr')}@{g.get('home_abbr')} "
        f"{g.get('away_score')}-{g.get('home_score')} {g.get('state')} "
        f"dd={g.get('down_distance') or '-'} {g.get('ball_on') or '-'} "
        f"poss={g.get('possession_id') or '-'} "
        f"lp={lp!r} qb[{scope}] "
        f"away={aq or ['-']} home={hq or ['-']}"
    )


def _http_get(url, params=None):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    label = _endpoint_label(url, params)
    t0 = time.monotonic()
    try:
        r = requests.get(
            url,
            params=params,
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            proxies=_request_proxies(),
        )
        ms = (time.monotonic() - t0) * 1000.0
        r.raise_for_status()
        data = r.json()
    except Exception as ex:
        ms = (time.monotonic() - t0) * 1000.0
        _dbg(f"GET {label} FAILED {ms:.0f}ms: {ex}")
        raise
    if "scoreboard" in url:
        _dbg(f"GET {label} -> {r.status_code} {ms:.0f}ms\n{_abbrev_scoreboard(data)}")
    elif "summary" in url:
        eid = (params or {}).get("event", "")
        _dbg(f"GET {label} -> {r.status_code} {ms:.0f}ms {_abbrev_summary(data, eid)}")
    else:
        keys = list(data.keys())[:12] if isinstance(data, dict) else type(data).__name__
        _dbg(f"GET {label} -> {r.status_code} {ms:.0f}ms keys={keys}")
    return data


def _ordinal_down(down):
    """1st–4th only. ESPN sends down=-1 when no down is active (timeout, kickoff)."""
    try:
        d = int(down)
    except (TypeError, ValueError):
        return ""
    return {1: "1st", 2: "2nd", 3: "3rd", 4: "4th"}.get(d, "")


def _period_clock_label(period):
    """'2nd' / 'OT' from an ESPN play period object."""
    if not isinstance(period, dict):
        return ""
    disp = (period.get("displayValue") or "").strip()
    if disp and not disp.isdigit():
        return disp
    try:
        n = int(period.get("number"))
    except (TypeError, ValueError):
        return disp
    return {1: "1st", 2: "2nd", 3: "3rd", 4: "4th"}.get(n, "OT" if n > 4 else disp)


def _play_clock_detail(raw):
    """'8:43 - 2nd' from a drive play, or '' when the play has no clock."""
    if not isinstance(raw, dict):
        return ""
    clock = raw.get("clock") if isinstance(raw.get("clock"), dict) else {}
    shown = (clock.get("displayValue") or "").strip()
    label = _period_clock_label(raw.get("period"))
    if shown and label:
        return f"{shown} - {label}"
    return ""


def _situation_is_useful(situation):
    """True when a situation object has a down, spot, or last play.

    Summary headers often include a situation key with none of those. That
    must not replace the scoreboard situation.
    """
    if not isinstance(situation, dict) or not situation:
        return False
    if (situation.get("downDistanceText") or situation.get("shortDownDistanceText")
            or situation.get("possessionText")):
        return True
    if _ordinal_down(situation.get("down")):
        return True
    last = situation.get("lastPlay")
    if isinstance(last, dict) and (last.get("text") or last.get("id")):
        return True
    if isinstance(last, str) and last.strip():
        return True
    return False


def _last_drive_play_raw(summary):
    """Newest drive play dict, or None. Does not invent a play."""
    drives = (summary or {}).get("drives") if isinstance(summary, dict) else None
    if not isinstance(drives, dict):
        return None
    ordered = list(drives.get("previous") or [])
    current = drives.get("current")
    if isinstance(current, dict):
        ordered.append(current)
    for drive in reversed(ordered):
        if not isinstance(drive, dict):
            continue
        for play in reversed(drive.get("plays") or []):
            if isinstance(play, dict) and (play.get("text") or play.get("id")):
                return play
    return None


def _fill_situation_from_play(sit, raw):
    """Fill empty situation fields from a drive play's end state."""
    if not isinstance(raw, dict) or not isinstance(sit, dict):
        return sit
    end = raw.get("end") if isinstance(raw.get("end"), dict) else {}
    if not sit.get("last_play"):
        text = (raw.get("text") or "").strip()
        if text:
            sit["last_play"] = text
    if not sit.get("down_distance"):
        dd = _clean_down_distance(
            end.get("downDistanceText") or end.get("shortDownDistanceText") or ""
        )
        if dd:
            sit["down_distance"] = dd
            sit["is_fourth_down"] = _is_fourth_down(end, dd)
    if not sit.get("ball_on"):
        spot = (end.get("possessionText") or "").strip()
        if spot:
            sit["ball_on"] = spot
    if not sit.get("possession_id"):
        team = end.get("team") if isinstance(end.get("team"), dict) else {}
        tid = str(team.get("id") or "")
        if tid:
            sit["possession_id"] = tid
    if not sit.get("is_red_zone"):
        try:
            yte = int(end.get("yardsToEndzone"))
        except (TypeError, ValueError):
            yte = None
        if yte is not None and 0 <= yte <= 20:
            sit["is_red_zone"] = True
    return sit


def _fields_from_play(play):
    """Card fields for one drive play. Omits anything the play does not carry."""
    if not isinstance(play, dict):
        return {}
    fields = {}
    text = (play.get("text") or "").strip()
    if text:
        fields["last_play"] = text
    dd = _clean_down_distance(play.get("end_down") or "")
    if dd:
        fields["down_distance"] = dd
        fields["is_fourth_down"] = bool(play.get("end_fourth"))
    spot = (play.get("end_spot") or "").strip()
    if spot:
        fields["ball_on"] = spot
    tid = str(play.get("end_team_id") or "")
    if tid:
        fields["possession_id"] = tid
    clock = play.get("clock_detail") or ""
    if clock:
        fields["status_detail"] = clock
    if play.get("end_yards_known"):
        fields["is_red_zone"] = bool(play.get("end_red_zone"))
    if play.get("away_score") is not None:
        fields["away_score"] = str(play["away_score"])
    if play.get("home_score") is not None:
        fields["home_score"] = str(play["home_score"])
    return fields


def _newest_play_clock(plays):
    for play in reversed(plays or []):
        clock = (play or {}).get("clock_detail") or ""
        if clock:
            return clock
    return ""


def _competitor_lines(competitor):
    """Points by period from ESPN linescores, in order (Q1, Q2, …)."""
    vals = []
    for row in (competitor or {}).get("linescores") or []:
        if isinstance(row, dict):
            val = row.get("displayValue")
            if val is None or val == "":
                val = row.get("value")
        else:
            val = row
        vals.append("" if val is None else str(val))
    return vals


def _period_header(index):
    if index < 4:
        return str(index + 1)
    if index == 4:
        return "OT"
    return f"{index - 3}OT"


def _last_play_is_break(text):
    """True for ESPN end-of-period last-play markers (not a live snap)."""
    t = re.sub(r"\s+", " ", (text or "").strip().upper())
    if not t:
        return False
    if t in (
        "END GAME", "END OF GAME", "END QUARTER", "END OF QUARTER",
        "END OF HALF", "END HALF",
    ):
        return True
    return bool(re.match(
        r"^END(\s+OF)?(\s+THE)?\s+(QUARTER|HALF|GAME)(\s+\d+)?$",
        t,
    ))


def _break_heading(game):
    """Center heading when the period is over. Empty during live play.

    End of 1st / halftime / end of 3rd / final → END 1ST, HALFTIME, END 3RD, FINAL.
    Two-minute warning is a dead-ball break too. When the board has no live
    clock, last-play END QUARTER / END OF HALF markers also count — stale
    possession must not win over those.
    """
    state = (game.get("state") or "").strip().lower()
    detail = str(game.get("status_detail") or "")
    blob = " ".join([
        detail,
        str(game.get("status") or ""),
    ]).lower().replace(".", " ")
    blob = re.sub(r"\s+", " ", blob).strip()
    if state == "post" or re.search(r"\bfinal\b", blob):
        return "FINAL"
    if "halftime" in blob or "half time" in blob or "end of half" in blob:
        return "HALFTIME"
    if "two-minute warning" in blob or "two minute warning" in blob:
        return "2 MIN WARN"
    match = re.search(
        r"end(?:\s+of)?(?:\s+the)?\s+(?:quarter\s+)?(1st|2nd|3rd|4th|1|2|3|4)\b",
        blob,
    )
    if not match and not re.search(r"\d{1,2}:\d{2}", detail):
        # Board still says "in" with no clock (common at quarter end); use
        # last-play END QUARTER N / END OF HALF before a stale possession id.
        lp = re.sub(r"\s+", " ", str(game.get("last_play") or "").lower())
        if "end of half" in lp or re.search(r"\bend\s+half\b", lp):
            return "HALFTIME"
        match = re.search(
            r"end(?:\s+of)?(?:\s+the)?\s+(?:quarter\s+)?(1st|2nd|3rd|4th|1|2|3|4)\b",
            lp,
        )
    if not match:
        return ""
    quarter = match.group(1).upper()
    quarter = {"1": "1ST", "2": "2ND", "3": "3RD", "4": "4TH"}.get(
        quarter, quarter,
    )
    if quarter == "2ND":
        return "HALFTIME"
    if quarter == "4TH":
        return "FINAL"
    return f"END {quarter}"


def _normalize_break_situation(game):
    """Clear stale down / spot / possession ESPN leaves on dead-ball breaks."""
    if not game or (game.get("state") or "") != "in":
        return game
    if not _break_heading(game):
        return game
    game["down_distance"] = ""
    game["ball_on"] = ""
    game["possession_id"] = ""
    game["is_red_zone"] = False
    game["is_fourth_down"] = False
    return game


def _possession_display_id(game):
    """Team id for the live possession football, or '' when it must stay hidden.

    Break headings (halftime, end of quarter, two-minute warning, final) and
    last-play END QUARTER markers win over a stale ESPN possession id. A
    possession with no ball spot is also hidden — same dead-ball case as the
    halftime scoreboard (down left on the board, spot gone).
    """
    if not game or (game.get("state") or "") != "in":
        return ""
    if _break_heading(game):
        return ""
    if _last_play_is_break(game.get("last_play")):
        return ""
    poss = str(game.get("possession_id") or "").strip()
    if not poss:
        return ""
    if not (game.get("ball_on") or "").strip():
        return ""
    return poss


def _clock_seconds(status_detail):
    """Remaining seconds from a clock like '5:46 - 2nd', or None."""
    text = (status_detail or "").strip()
    match = re.search(r"(\d{1,2}):(\d{2})", text)
    if not match:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def _period_sort_key(label):
    """Quarter/OT order for comparing live clock details."""
    text = (label or "").strip().lower()
    if text in ("1st", "1"):
        return 1
    if text in ("2nd", "2"):
        return 2
    if text in ("3rd", "3"):
        return 3
    if text in ("4th", "4"):
        return 4
    if text.startswith("ot"):
        return 5
    return None


def _clock_detail_progress(status_detail):
    """Later-in-game sort key for '5:41 - 3rd'; None if not a running clock."""
    text = (status_detail or "").strip()
    match = re.search(
        r"(?:(1st|2nd|3rd|4th|ot)\s+)?"
        r"(\d{1,2}):(\d{2})"
        r"(?:\s*-\s*(1st|2nd|3rd|4th|ot(?:\s*\d+)?))?",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    quarter = (match.group(1) or match.group(4) or "").lower()
    period = _period_sort_key(quarter)
    if period is None:
        return None
    seconds = int(match.group(2)) * 60 + int(match.group(3))
    return (period, -seconds)


def _board_clock_covers_play(board, play_clock):
    """True when scoreboard detail is newer/equal (or a period break)."""
    board = (board or "").strip()
    play_clock = (play_clock or "").strip()
    if not board:
        return False
    if not play_clock or board == play_clock:
        return True
    board_prog = _clock_detail_progress(board)
    play_prog = _clock_detail_progress(play_clock)
    if board_prog is not None and play_prog is not None:
        return board_prog >= play_prog
    # Board left MM:SS form (halftime / end of period / etc.).
    if board_prog is None and play_prog is not None:
        return True
    return False


def _clock_under_two_minutes(status_detail):
    """True when the shown clock is 2:00 or less in the 2nd, 4th, or OT."""
    text = (status_detail or "").strip()
    match = re.search(
        r"(?:(1st|2nd|3rd|4th|ot)\s+)?"
        r"(\d{1,2}):(\d{2})"
        r"(?:\s*-\s*(1st|2nd|3rd|4th|ot))?",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return False
    quarter = (match.group(1) or match.group(4) or "").lower()
    if quarter not in ("2nd", "4th", "ot"):
        return False
    seconds = int(match.group(2)) * 60 + int(match.group(3))
    return seconds <= 2 * 60


def _clock_over_two_minutes(status_detail):
    """True when a parseable game clock is strictly over 2:00."""
    seconds = _clock_seconds(status_detail)
    return seconds is not None and seconds > 2 * 60


def _split_clock_line(text):
    """Split '5:46 - 2ND' into (time, dash, quarter). Missing parts are ''."""
    match = re.match(
        r"^(\d{1,2}:\d{2})(\s*-\s*)(.*)$",
        (text or "").strip(),
    )
    if not match:
        return (text or "", "", "")
    return match.group(1), match.group(2), match.group(3)


def _sit_color_segments(text):
    """Split a down line so '&' and the 'on'/'ON' connector can be drawn white.

    Only the standalone separator tokens are marked — '&' as a character and
    'on'/'ON' as a whole word (word boundaries, case-insensitive), so letters
    inside team names or other text are not whitened.
    """
    parts = []
    src = text or ""
    pos = 0
    for m in re.finditer(r"&|\bon\b", src, flags=re.IGNORECASE):
        if m.start() > pos:
            parts.append((src[pos:m.start()], False))
        parts.append((m.group(), True))
        pos = m.end()
    if pos < len(src):
        parts.append((src[pos:], False))
    return parts


def _as_bool(val):
    """Coerce ESPN JSON booleans that sometimes arrive as strings."""
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes")
    return bool(val)


def _is_fourth_down(situation, down_text=""):
    """True when ESPN situation is 4th down (numeric or '4th…' text)."""
    try:
        if int(situation.get("down")) == 4:
            return True
    except (TypeError, ValueError, AttributeError):
        pass
    text = (down_text or "").strip().lower()
    if not text and isinstance(situation, dict):
        text = (
            situation.get("downDistanceText")
            or situation.get("shortDownDistanceText")
            or ""
        ).strip().lower()
    return text.startswith("4th")


def _short_network_name(name):
    """Map ESPN broadcast labels to short ticker names (CBS, AMZN, …)."""
    raw = (name or "").strip()
    if not raw:
        return ""
    key = re.sub(r"\s+", " ", raw).lower()
    mapped = {
        "prime video": "AMZN",
        "amazon prime video": "AMZN",
        "amazon prime": "AMZN",
        "amazon": "AMZN",
        "nfl network": "NFLN",
        "nfln": "NFLN",
        "espn+": "ESPN+",
        "espn plus": "ESPN+",
        "disney+": "DISNEY+",
        "peacock": "PEACOCK",
        "netflix": "NFLX",
        "paramount+": "P+",
        "paramount plus": "P+",
    }
    if key in mapped:
        return mapped[key]
    # Already short network codes (CBS, FOX, NBC, ESPN, ABC, …)
    if len(raw) <= 5:
        return raw.upper()
    return raw


def _competition_broadcast(comp):
    """One short national (or first) broadcast name from competition media."""
    for bc in (comp or {}).get("broadcasts") or []:
        names = bc.get("names") or []
        if names:
            short = _short_network_name(names[0])
            if short:
                return short
    for geo in (comp or {}).get("geoBroadcasts") or []:
        media = geo.get("media") or {}
        short = _short_network_name(
            media.get("shortName") or media.get("name") or geo.get("type", {}).get("shortName")
        )
        if short:
            return short
    return ""


def _competition_spread(comp):
    """Pregame spread text like 'NYJ -3.5' from competition odds details."""
    odds = (comp or {}).get("odds") or []
    if isinstance(odds, dict):
        odds = [odds]
    for entry in odds:
        if not isinstance(entry, dict):
            continue
        details = (entry.get("details") or "").strip()
        if details:
            return details
        spread = entry.get("spread")
        if spread is None:
            continue
        fav = ""
        for side in ("homeTeamOdds", "awayTeamOdds"):
            side_odds = entry.get(side) or {}
            if side_odds.get("favorite"):
                team = side_odds.get("team") or {}
                fav = (team.get("abbreviation") or "").strip()
                if fav:
                    break
        try:
            spr = abs(float(spread))
        except (TypeError, ValueError):
            continue
        if fav:
            return f"{fav} -{spr:g}"
    return ""


def _competition_total(comp):
    """Pregame over/under text like 'O/U 48.5' from competition odds."""
    odds = (comp or {}).get("odds") or []
    if isinstance(odds, dict):
        odds = [odds]
    for entry in odds:
        if not isinstance(entry, dict):
            continue
        ou = entry.get("overUnder")
        if ou is None:
            ou = entry.get("overUnderLine")
        if ou is None:
            continue
        try:
            val = float(ou)
        except (TypeError, ValueError):
            text = str(ou).strip()
            if text:
                return f"O/U {text}"
            continue
        return f"O/U {val:g}"
    return ""


def _pregame_odds_candidates(game):
    """Spread and/or O/U strings for the rotating pregame odds line."""
    spr = (game.get("spread") or "").strip()
    tot = (game.get("total") or "").strip()
    out = []
    if spr:
        out.append(spr)
    if tot:
        out.append(tot)
    return out


def _pregame_odds_label(game, rotate_index=0):
    """Rotate spread ↔ O/U on the pregame center (same 5s index as kickoff/QB)."""
    cands = _pregame_odds_candidates(game)
    if not cands:
        return ""
    if len(cands) == 1:
        return cands[0]
    return cands[int(rotate_index) % 2]


def _drive_summary_line(summary):
    """Short current-drive line: '12 plays, 75 yards'. Empty if incomplete."""
    drives = (summary or {}).get("drives") or {}
    current = drives.get("current")
    if not current:
        return ""
    plays = current.get("offensivePlays")
    yards = current.get("yards")
    if plays is None or yards is None:
        # Some payloads only put the short form in description.
        desc = (current.get("description") or "").strip()
        match = re.match(
            r"(\d+)\s+plays?,\s+(-?\d+)\s+yards?",
            desc,
            flags=re.IGNORECASE,
        )
        if not match:
            return ""
        plays, yards = match.group(1), match.group(2)
    try:
        plays_n = int(plays)
        yards_n = int(yards)
    except (TypeError, ValueError):
        return ""
    return f"{plays_n} plays, {yards_n} yards"


RED_ZONE_COLOR = "#FF3030"
# Short marker between the record and the team name (not a card-edge strip).
_RED_ZONE_LAMP_PX = 4
_RED_ZONE_LAMP_HPAD = 4  # clear px on each side of the bar
_RED_ZONE_LAMP_VPAD = 2  # extends this far above and below the name caps
_RZ_LAMP_TEXT_KEY = "rz_lamp"


def _norm_team_abbr(abbr):
    """ESPN abbreviation, with a few historical aliases folded together."""
    key = (abbr or "").strip().upper()
    return {
        "WAS": "WSH",
        "WFT": "WSH",
        "JAC": "JAX",
    }.get(key, key)


def _parse_ball_spot(text):
    """Field marker from 'NYG 45', 'ball on NYG 45', or '50'.

    Returns (abbr, yards). Abbr is empty when the feed only gives the number.
    None when the spot cannot be read. yards is the painted yard line (1–50),
    not an absolute 1–99 field position.
    """
    raw = (text or "").strip()
    raw = re.sub(r"^ball\s+on\s+", "", raw, flags=re.IGNORECASE).strip()
    raw = re.sub(r"\s+", " ", raw).upper()
    if not raw or raw in ("MIDFIELD", "MID FIELD"):
        return None
    if raw in ("50", "MID 50", "50 YARD LINE", "MIDFIELD 50"):
        return ("", 50)
    match = re.match(r"^(?:([A-Z]{2,4})\s+)?(\d{1,2})$", raw)
    if not match:
        return None
    try:
        yards = int(match.group(2))
    except (TypeError, ValueError):
        return None
    return (match.group(1) or "", yards)


def _spot_text_for_zone(game):
    """Yard spot already stored on the game (possession text, else 'at TEAM NN')."""
    spot = (game.get("ball_on") or "").strip()
    if spot:
        return spot
    down = (game.get("down_distance") or "").strip()
    match = re.search(
        r"\bat\s+([A-Za-z]{2,4}\s+\d{1,2}|\d{1,2})\s*$",
        down,
        flags=re.IGNORECASE,
    )
    return match.group(1).strip() if match else ""


def _possession_side(game):
    """('away'|'home', offense abbr, defense abbr) from possession_id.

    One side only. If both team ids equal the possession id, mark the away side.
    Uses the same break / dead-ball rules as the possession football.
    """
    poss = str(_possession_display_id(game) or "")
    if not poss:
        return None
    away_id = str(game.get("away_id") or "")
    home_id = str(game.get("home_id") or "")
    away_abbr = _norm_team_abbr(game.get("away_abbr"))
    home_abbr = _norm_team_abbr(game.get("home_abbr"))
    away_has = bool(away_id) and poss == away_id
    home_has = bool(home_id) and poss == home_id
    if away_has:
        return ("away", away_abbr, home_abbr)
    if home_has:
        return ("home", home_abbr, away_abbr)
    return None


def _red_zone_chrome(game):
    """Live red-zone / goal-line chrome, or None.

    Opponent's 20 or closer only. Own side, midfield, and unknown territory
    return None. Pregame, final, halftime, and other dead-ball breaks return
    None. pulse is true inside the opponent's 10 so the name-row lamp can
    breathe in the GUI paint instead of being baked into the cached card.
    prefix is GOAL LINE at the 5 and in, otherwise RED ZONE.
    """
    if not game or (game.get("state") or "") != "in":
        return None
    if _break_heading(game):
        return None
    side_info = _possession_side(game)
    if not side_info:
        return None
    side, poss_abbr, opp_abbr = side_info
    parsed = _parse_ball_spot(_spot_text_for_zone(game))
    if not parsed:
        return None
    abbr, yards = parsed
    abbr = _norm_team_abbr(abbr)
    if yards <= 0 or yards >= 50:
        return None
    if not abbr or not opp_abbr:
        return None
    if abbr == poss_abbr or abbr != opp_abbr:
        return None
    if yards > 20:
        return None
    return {
        "prefix": "GOAL LINE" if yards <= 5 else "RED ZONE",
        "pulse": yards <= 10,
        "side": side,
        "yards": yards,
    }


def _red_zone_pulse_alpha():
    """Opacity for the inside-the-10 lamp. One cycle ≈ 0.9s.

    Phase is the repaint clock (vblank / scroll tick). No extra QTimer.
    """
    wave = math.sin(time.perf_counter() * (2.0 * math.pi / 0.9))
    return 0.30 + 0.70 * ((wave + 1.0) * 0.5)


def _rz_record_name_gap(has_record, lamp_on, space_w):
    """Pixels between the record and the team name.

    The usual single space stays. A red-zone side widens that slot just
    enough for the thin bar plus a little clear space on each side, so the
    bar does not sit on the record or the name. No record still gets the
    slot, on the record side of the name.
    """
    base = int(space_w) if has_record else 0
    if not lamp_on:
        return base
    slot = int(_RED_ZONE_LAMP_PX + 2 * _RED_ZONE_LAMP_HPAD)
    return max(base, slot)


def _rz_lamp_rect(gap_x, gap_w, baseline, cap):
    """Card-local logical rect: thin bar, name-cap tall, centered in the gap.

    baseline is the team-name drawText y. cap is the capital height, so the
    bar tracks the name row (slightly taller than the caps), not the card.
    """
    bar_w = float(_RED_ZONE_LAMP_PX)
    gap_w = float(gap_w)
    x = float(gap_x) + max(0.0, (gap_w - bar_w) / 2.0)
    cap = max(1.0, float(cap))
    h = cap + 2.0 * _RED_ZONE_LAMP_VPAD
    y = float(baseline) - cap - _RED_ZONE_LAMP_VPAD
    return (x, y, bar_w, h)


def _paint_rz_lamp(painter, x, y, w, h):
    """Solid red name-row marker. Caller sets painter opacity for the pulse."""
    w = float(w)
    h = float(h)
    if w <= 0 or h <= 0:
        return
    painter.fillRect(
        QtCore.QRectF(float(x), float(y), w, h),
        QtGui.QColor(RED_ZONE_COLOR),
    )


def _remember_rz_lamp(image, rect):
    """Store the pulse lamp in card-local logical px so the GUI stamp matches."""
    if image is None or rect is None:
        return
    x, y, w, h = rect
    image.setText(
        _RZ_LAMP_TEXT_KEY,
        f"{float(x):.3f},{float(y):.3f},{float(w):.3f},{float(h):.3f}",
    )


def _read_rz_lamp(image):
    if image is None:
        return None
    raw = image.text(_RZ_LAMP_TEXT_KEY) or ""
    parts = raw.split(",")
    if len(parts) != 4:
        return None
    try:
        x, y, w, h = (float(p) for p in parts)
    except ValueError:
        return None
    if w <= 0 or h <= 0:
        return None
    return (x, y, w, h)


def _stamp_rz_pulse(painter, image, card_x, card_y, card_w, view_h):
    """Pulse lamp in the same slot the cached card would have baked.

    card_x / card_y are the scroll position of the card in logical widget
    pixels (the same origin drawImage uses). Device pixel ratio stays on the
    widget painter; the image's ratio is only used to recover the card's
    logical size so a taller destination maps the name row, not the card top.
    """
    rect = _read_rz_lamp(image)
    if not rect or image is None:
        return
    lx, ly, lw, lh = rect
    dpr = float(image.devicePixelRatio()) or 1.0
    src_w = image.width() / dpr
    src_h = image.height() / dpr
    if src_w <= 0 or src_h <= 0 or card_w <= 0 or view_h <= 0:
        return
    sx = float(card_w) / src_w
    sy = float(view_h) / src_h
    _paint_rz_lamp(
        painter,
        float(card_x) + lx * sx,
        float(card_y) + ly * sy,
        lw * sx,
        lh * sy,
    )


def _scroll_pulse_side(metas, index):
    """'away'/'home' when this cached card needs a pulsing name-row lamp."""
    if not metas or index < 0 or index >= len(metas):
        return ""
    meta = metas[index] or {}
    side = meta.get("rz_pulse") or ""
    return side if side in ("away", "home") else ""


def _sit_word_color(game, clock_blue, settings):
    """Fill color for down/distance words (markers stay white separately).

    Priority (highest wins): live red zone / goal line, else 4th down gold,
    else possession team color, else clock-blue / white. Red zone is the
    opponent's 20 or closer — the ESPN flag alone does not recolor the line.
    """
    if _red_zone_chrome(game):
        return RED_ZONE_COLOR
    if game.get("is_fourth_down"):
        return "#FFD700"
    poss = str(_possession_display_id(game) or "")
    if poss:
        if poss == str(game.get("away_id") or ""):
            return get_team_color(game.get("away_name") or "", settings)
        if poss == str(game.get("home_id") or ""):
            return get_team_color(game.get("home_name") or "", settings)
    return "#00BFFF" if clock_blue else "#FFFFFF"


def _glyph_line(fm, text, fallback="A"):
    """Visual line height and baseline offset from the top of the glyphs."""
    sample = text or fallback
    br = fm.tightBoundingRect(sample)
    if br.width() <= 0 or br.height() <= 0:
        br = fm.boundingRect(sample)
    if br.height() <= 0:
        return fm.ascent() + fm.descent(), fm.ascent()
    ascent = -br.top() if br.top() < 0 else br.height()
    return br.height(), ascent


def _min_wrap_width(fm, text, max_lines):
    """Narrowest width that wraps text into max_lines without clipping a word."""
    words = (text or "").split()
    if not words or fm is None:
        return 0
    longest = max(int(fm.horizontalAdvance(w)) for w in words)
    full = int(fm.horizontalAdvance(text))
    if full <= longest or int(max_lines) <= 1:
        return full

    def _nlines(width):
        lines = 1
        cur = words[0]
        for word in words[1:]:
            trial = cur + " " + word
            if fm.horizontalAdvance(trial) <= width:
                cur = trial
            else:
                lines += 1
                cur = word
        return lines

    lo, hi = longest, full
    best = full
    while lo <= hi:
        mid = (lo + hi) // 2
        if _nlines(mid) <= int(max_lines):
            best = mid
            hi = mid - 1
        else:
            lo = mid + 1
    return int(best)


def _stable_live_center_width(time_m, sit_m, play_m):
    """Width of the live center column. Fixed samples, not the current string.

    A one-line "GOAL LINE  1ST & GOAL ON WSH 49" is much wider than the clock
    or a timeout line. Reserving that full advance and centering the shorter
    lines left the empty side gaps. The column is the wider of the clock, a
    long down-and-distance, a long timeout (play face), and that goal-line
    sample once it wraps to two lines — no pad inside the column.
    """
    clock = int(time_m.horizontalAdvance("12:00 - 2ND"))
    down = int(sit_m.horizontalAdvance("4TH & 25 ON WSH 49")) if sit_m is not None else 0
    timeout = (
        int(play_m.horizontalAdvance("OFFICIAL TIMEOUT AT 02:06"))
        if play_m is not None else 0
    )
    zone = (
        _min_wrap_width(sit_m, "GOAL LINE  1ST & GOAL ON WSH 49", 2)
        if sit_m is not None else 0
    )
    return max(clock, down, timeout, zone, 48)


def _live_center_rows(height, time_m, sit_m, play_m, clock_text, situation_line,
                      play_lines, gap=1, max_play_lines=2, sit_lines=None):
    """Fixed vertical slots for live clock / down / play wrap lines.

    The clock row is always the same, even when down or last play is empty.
    Slots are centered in the bar as a group so the time sits in the upper
    half (above the score midline) without hugging the top edge.
    Last-play lines are nudged down slightly; clock and down stay put.
    max_play_lines is 2 or 3 — height fit may drop from 3 to 2.
    sit_lines (up to two) overrides the single situation_line. Pass two
    samples when measuring the worst-case stack so a red-zone wrap does not
    later change the font size or the column width.
    """
    play_nudge = 2  # px; last-play only — do not move clock / down
    n_play = 3 if int(max_play_lines) >= 3 else 2
    if sit_lines is None:
        sit_lines = [situation_line] if situation_line else []
    sit_lines = [ln for ln in sit_lines if ln][:2]
    n_sit = max(1, len(sit_lines))
    clock_h, clock_a = _glyph_line(time_m, clock_text or "0:00 - 2ND")
    sit_sample = sit_lines[0] if sit_lines else "1ST & 10 ON AAA 00"
    sit_h, sit_a = _glyph_line(sit_m, sit_sample)
    play_sample = (play_lines[0] if play_lines else "LAST PLAY")
    play_h, play_a = _glyph_line(play_m, play_sample)
    clock_to_sit = max(4, gap + 3)
    sit_to_sit = max(1, gap)
    sit_to_play = max(3, gap + 2)
    play_to_play = gap
    reserved = (
        clock_h + n_sit * sit_h + n_play * play_h
        + clock_to_sit + sit_to_sit * (n_sit - 1) + sit_to_play
        + play_to_play * (n_play - 1)
    )
    y0 = max(2, (int(height) - reserved) // 2)
    sit_y = y0 + clock_h + clock_to_sit
    sit2_y = sit_y + sit_h + sit_to_sit
    play_anchor = sit2_y if n_sit >= 2 else sit_y
    play_y = play_anchor + sit_h + sit_to_play + play_nudge
    play2_y = play_y + play_h + play_to_play
    play3_y = play2_y + play_h + play_to_play
    # Keep play lines inside the bar if the nudge would clip the bottom.
    last_bottom = (play3_y if n_play >= 3 else play2_y) + play_h
    overflow = last_bottom - int(height)
    if overflow > 0:
        play_y = max(play_anchor + sit_h + sit_to_play, play_y - overflow)
        play2_y = play_y + play_h + play_to_play
        play3_y = play2_y + play_h + play_to_play
    return {
        "time": (y0, clock_a),
        "sit": (sit_y, sit_a),
        "sit2": (sit2_y, sit_a),
        "play": (play_y, play_a),
        "play2": (play2_y, play_a),
        "play3": (play3_y, play_a),
        "reserved": reserved,
        "max_play_lines": n_play,
    }


def _prepare_linescore(font, game, height, heading="", heading_font=None):
    """Period table (Q1–Q4, OT if present): header, away, home. No total column.

    None if ESPN sent no lines. OT / 2OT columns appear only when linescores
    include those periods — never invented.
    """
    away_q = list(game.get("away_lines") or [])
    home_q = list(game.get("home_lines") or [])
    if not away_q and not home_q:
        return None
    n = max(len(away_q), len(home_q), 4)

    def _pad(vals):
        vals = list(vals) + [""] * (n - len(vals))
        return [str(v) for v in vals[:n]]

    rows = [
        [""] + [_period_header(i) for i in range(n)],
        [str(game.get("away_abbr") or "").upper()] + _pad(away_q),
        [str(game.get("home_abbr") or "").upper()] + _pad(home_q),
    ]
    face = QtGui.QFont(font)
    # Smaller than the down/play faces; the heading stays the larger line.
    px = max(8, int(height * 0.125))
    head_h = 0
    head_w = 0
    if heading and heading_font is not None:
        head_fm = QtGui.QFontMetrics(heading_font)
        head_h = head_fm.ascent() + head_fm.descent() + 2
        head_w = head_fm.horizontalAdvance(heading)
    while px > 7:
        face.setPixelSize(px)
        fm = QtGui.QFontMetrics(face)
        if head_h + 3 * (fm.ascent() + fm.descent()) + 2 <= height:
            break
        px -= 1
    fm = QtGui.QFontMetrics(face)
    gap = max(5, px // 2 + 1)
    cols = len(rows[0])
    col_w = []
    for c in range(cols):
        w = max(fm.horizontalAdvance(row[c]) for row in rows)
        if c > 0:
            w = max(w, fm.horizontalAdvance("00"))
        col_w.append(int(w))
    table_w = int(sum(col_w) + gap * (cols - 1))
    return {
        "font": face,
        "fm": fm,
        "rows": rows,
        "col_w": col_w,
        "gap": gap,
        "width": max(table_w, int(head_w)),
        "heading": heading,
        "heading_font": heading_font,
        "head_h": head_h,
    }


def _draw_linescore(painter, left, width, height, table, away_color, home_color):
    """Draw the break heading, then the quarter table underneath it."""
    fm = table["fm"]
    rows = table["rows"]
    col_w = table["col_w"]
    gap = table["gap"]
    line_h = fm.ascent() + fm.descent()
    table_h = 3 * line_h
    head_h = int(table.get("head_h") or 0)
    stack_h = head_h + table_h
    y0 = (height - stack_h) // 2
    heading = table.get("heading") or ""
    heading_font = table.get("heading_font")
    if heading and heading_font is not None and head_h:
        head_fm = QtGui.QFontMetrics(heading_font)
        painter.setFont(heading_font)
        tw = head_fm.horizontalAdvance(heading)
        painter.setPen(QtGui.QColor("#FFFFFF"))
        painter.drawText(
            int(left + (width - tw) // 2),
            int(y0 + head_fm.ascent()),
            heading,
        )
        y0 += head_h
    x0 = left + max(0, (width - (sum(col_w) + gap * (len(col_w) - 1))) // 2)
    painter.setFont(table["font"])
    colors = ("#9A9A9A", away_color, home_color)
    for r, row in enumerate(rows):
        baseline = y0 + r * line_h + fm.ascent()
        x = x0
        for c, text in enumerate(row):
            if not text:
                x += col_w[c] + gap
                continue
            if r == 0:
                fill = "#9A9A9A"
            elif c == 0:
                fill = colors[r]
            else:
                fill = "#FFFFFF"
            tw = fm.horizontalAdvance(text)
            tx = x if c == 0 else x + (col_w[c] - tw) // 2
            painter.setPen(QtGui.QColor(fill))
            painter.drawText(int(tx), int(baseline), text)
            x += col_w[c] + gap


def _timeout_remaining(value):
    """Timeouts left this half, clamped to 0–3. None when ESPN omits the field."""
    if value is None or value == "":
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return max(0, min(3, n))


def _clean_down_distance(text):
    """Drop placeholder down text such as '-1th & 0'."""
    text = (text or "").strip()
    if not text:
        return ""
    if text.startswith("-"):
        return ""
    if re.match(r"^-?\d+th\b", text, flags=re.IGNORECASE):
        return ""
    if re.search(r"&\s*0\s*$", text) and "goal" not in text.lower():
        return ""
    return text


# Generational / suffix tokens kept with the surname (Beckham Jr., Cook III, …)
_NAME_SUFFIXES = frozenset({
    "jr", "jr.", "sr", "sr.",
    "ii", "iii", "iv", "v",
})


def _is_name_suffix(token):
    t = (token or "").strip().lower()
    return t in _NAME_SUFFIXES or t.rstrip(".") in ("jr", "sr")


def _is_name_initial(token):
    """True for 'O.' / 'J' style leading initials from shortName."""
    t = (token or "").strip()
    if not t:
        return False
    if t.endswith(".") and len(t) <= 3:
        return True
    return len(t) == 1 and t.isalpha()


def format_player_lastname(athlete_or_name):
    """Display surname including multi-part / suffix (e.g. 'Beckham Jr.', 'Penix Jr.').

    Prefers ESPN athlete ``lastName`` when present; otherwise derives from
    display/full/short name without dropping Jr/Sr/II–V.
    """
    if isinstance(athlete_or_name, dict):
        ln = (athlete_or_name.get("lastName") or "").strip()
        if ln:
            return ln
        full = (
            athlete_or_name.get("displayName")
            or athlete_or_name.get("fullName")
            or athlete_or_name.get("shortName")
            or ""
        )
    else:
        full = str(athlete_or_name or "")
    full = full.strip()
    if not full:
        return "Player"
    parts = full.split()
    # Drop leading initials: "O. Beckham Jr." → ["Beckham", "Jr."]
    while len(parts) > 1 and _is_name_initial(parts[0]):
        parts = parts[1:]
    if not parts:
        return "Player"
    if len(parts) >= 2 and _is_name_suffix(parts[-1]):
        # Avoid returning bare "Jr." — keep surname + suffix
        return f"{parts[-2]} {parts[-1]}"
    # MLB-style: 3+ tokens without formal suffix → last two (covers some multi-word surnames)
    if len(parts) > 2:
        return " ".join(parts[-2:])
    return parts[-1]


def _qb_last_name(athlete):
    return format_player_lastname(athlete if isinstance(athlete, dict) else {"displayName": athlete})


def _athlete_jersey(athlete):
    """Jersey number string from ESPN athlete dict, or ''."""
    if not isinstance(athlete, dict):
        return ""
    j = athlete.get("jersey") or athlete.get("jerseyNumber") or ""
    j = str(j).strip()
    return j


def _qb_line_segments(name, yds, td, inter, jersey="", catt=""):
    """Mixed-size parts for under-name QB stats (same face; labels 1px smaller).

    Format: #16 Lawrence 20/33 182 YDS, 3 TD, 1 INT
    Full size (True): #jersey, last name, C/ATT, yards, TD count, INT count.
    Label size (False): spaces and YDS/TD/INT labels (+ punctuation). No 'QB'.
    """
    yds = str(yds).replace(",", "")
    segs = []
    if jersey:
        segs.append((f"#{jersey}", True))
        segs.append((" ", False))
    segs.extend([
        (str(name), True),
        (" ", False),
    ])
    if catt:
        segs.extend([
            (str(catt), True),
            (" ", False),
        ])
    segs.extend([
        (str(yds), True),
        (" YDS, ", False),
        (str(td), True),
        (" TD, ", False),
        (str(inter), True),
        (" INT", False),
    ])
    return segs


def _format_qb_line(name, yds, td, inter, jersey="", catt=""):
    """Plain-text QB stats line (debug / visual-key); see _qb_line_segments for size."""
    return "".join(t for t, _ in _qb_line_segments(name, yds, td, inter, jersey, catt))


def _qb_segments_width(segments, full_font, label_font, faux_bold=False):
    """Width of QB segments using full-size vs label (size-1) fonts."""
    if not segments:
        return 0
    full_m = QtGui.QFontMetrics(full_font)
    label_m = QtGui.QFontMetrics(label_font)
    total = 0
    for text, is_full in segments:
        if not text:
            continue
        total += (full_m if is_full else label_m).horizontalAdvance(text)
        if is_full and faux_bold:
            total += 1  # 1px double-draw expands the glyph
    return total


def _draw_mixed_text(painter, x, y, segments, full_font, label_font, fill_color,
                     glow=False, glow_color="#FFFFFF", faux_bold=False):
    """Draw sequential text segments with full-size vs label (smaller) fonts.

    Both fonts are expected to be the same face/weight (e.g. Gotham Black);
    label_font is typically 1px smaller. drawText uses baseline y so smaller
    labels sit on the same baseline as full-size glyphs.

    When faux_bold is True (legacy single-weight faces), full-size segments are
    drawn twice with a 1px horizontal offset so they read heavier.
    """
    cx = float(x)
    for text, is_full in segments:
        if not text:
            continue
        font = full_font if is_full else label_font
        painter.setFont(font)
        ix = int(round(cx))
        do_faux = bool(is_full and faux_bold)
        if glow:
            _draw_text_glow(painter, ix, y, text, fill_color, glow_color)
            if do_faux:
                _draw_text_glow(painter, ix + 1, y, text, fill_color, glow_color)
        else:
            painter.setPen(QtGui.QColor(fill_color))
            painter.drawText(ix, y, text)
            if do_faux:
                painter.drawText(ix + 1, y, text)
        cx += QtGui.QFontMetrics(font).horizontalAdvance(text)
        if do_faux:
            cx += 1


def _parse_catt(catt):
    """Parse '14/20' or '14-20' → (display '14/20', attempts int)."""
    if not catt:
        return "", 0
    sep = "/" if "/" in catt else ("-" if "-" in catt else None)
    if not sep:
        return str(catt), 0
    parts = catt.split(sep, 1)
    try:
        attempts = int(parts[1].replace(",", "").strip())
        return f"{parts[0].strip()}/{parts[1].strip()}", attempts
    except (ValueError, IndexError):
        return str(catt), 0


def _parse_passing_athletes(boxscore_players, team_id):
    """Game boxscore QBs with attempts >= QB_MIN_ATTEMPTS (live / final)."""
    qbs = []
    if not boxscore_players:
        return qbs
    for block in boxscore_players:
        tid = str((block.get("team") or {}).get("id") or "")
        if team_id and tid != str(team_id):
            continue
        for cat in block.get("statistics") or []:
            if (cat.get("name") or "").lower() != "passing":
                continue
            labels = cat.get("labels") or []

            def _idx(label):
                try:
                    return labels.index(label)
                except ValueError:
                    return -1

            for ath in cat.get("athletes") or []:
                stats = ath.get("stats") or []
                catt = stats[_idx("C/ATT")] if 0 <= _idx("C/ATT") < len(stats) else ""
                yds = stats[_idx("YDS")] if 0 <= _idx("YDS") < len(stats) else "0"
                td = stats[_idx("TD")] if 0 <= _idx("TD") < len(stats) else "0"
                inter = stats[_idx("INT")] if 0 <= _idx("INT") < len(stats) else "0"
                completes, attempts = _parse_catt(catt)
                if attempts < QB_MIN_ATTEMPTS:
                    continue
                athlete = ath.get("athlete") or {}
                last = _qb_last_name(athlete)
                jersey = _athlete_jersey(athlete)
                segs = _qb_line_segments(last, yds, td, inter, jersey, completes)
                qbs.append({
                    "name": last,
                    "jersey": jersey,
                    "line": _format_qb_line(last, yds, td, inter, jersey, completes),
                    "segments": segs,
                    "attempts": attempts,
                    "scope": "game",
                })
    return qbs


def _stat_col_index(labels, keys, *names):
    """Index of a boxscore column by label or key (case-insensitive)."""
    lab = [str(x).upper() for x in (labels or [])]
    kee = [str(x).upper() for x in (keys or [])]
    for name in names:
        n = str(name).upper()
        if n in lab:
            return lab.index(n)
        if n in kee:
            return kee.index(n)
    return -1


def _stat_float(value):
    try:
        return float(str(value or "0").replace(",", "").replace("T", "").strip() or 0)
    except ValueError:
        return 0.0


def _stat_compact(value):
    """'181' or '1.5' with no thousands separators."""
    s = str(value or "").replace(",", "").strip()
    if not s:
        return ""
    try:
        n = float(s)
        if n == int(n):
            return str(int(n))
        return s
    except ValueError:
        return s


def _stat_at(stats, labels, keys, *names):
    idx = _stat_col_index(labels, keys, *names)
    if idx < 0 or idx >= len(stats or []):
        return ""
    return str((stats or [])[idx] or "").strip()


def _boxscore_block(players, team_id, abbr=""):
    tid = str(team_id or "")
    ab = (abbr or "").upper()
    for block in players or []:
        team = block.get("team") or {}
        if tid and str(team.get("id") or "") == tid:
            return block
    if ab:
        for block in players or []:
            team = block.get("team") or {}
            if (team.get("abbreviation") or "").upper() == ab:
                return block
    return None


def _boxscore_category(block, *names):
    want = {n.lower() for n in names}
    for cat in (block or {}).get("statistics") or []:
        if (cat.get("name") or "").lower() in want:
            return cat
        if (cat.get("displayName") or "").lower() in want:
            return cat
    return None


def _unwrap_boxscore_athlete(row_or_athlete):
    if isinstance(row_or_athlete, dict):
        inner = row_or_athlete.get("athlete")
        if isinstance(inner, dict):
            return inner
        return row_or_athlete
    return {}


def _athlete_short_dot_name(athlete):
    """ESPN shortName ('C. Ward') or first-initial + last name."""
    athlete = _unwrap_boxscore_athlete(athlete)
    if not isinstance(athlete, dict):
        return "Player"
    short = (athlete.get("shortName") or "").strip()
    if short:
        return short
    last = format_player_lastname(athlete)
    first = (athlete.get("firstName") or "").strip()
    if first:
        return f"{first[0].upper()}. {last}"
    disp = (athlete.get("displayName") or athlete.get("fullName") or "").strip()
    parts = disp.split()
    if len(parts) >= 2 and parts[0]:
        return f"{parts[0][0].upper()}. {last}"
    return last or "Player"


def _athlete_pos_abbr(athlete):
    athlete = _unwrap_boxscore_athlete(athlete)
    if not isinstance(athlete, dict):
        return ""
    pos = athlete.get("position")
    if isinstance(pos, dict):
        return (pos.get("abbreviation") or pos.get("displayName") or "").strip().upper()
    if isinstance(pos, str):
        return pos.strip().upper()
    return ""


def _postgame_player_clause(athlete, bits):
    name = _athlete_short_dot_name(athlete)
    pos = _athlete_pos_abbr(athlete)
    head = f"{name} {pos}".strip() if pos else name
    extras = [b for b in bits if b]
    if extras:
        return f"{head}, {', '.join(extras)}"
    return head


def _pick_boxscore_leader(cat, *score_names):
    """Athlete with the highest numeric value in the named column; else first listed."""
    if not cat:
        return None, [], [], [], -1, 0.0
    labels = cat.get("labels") or []
    keys = cat.get("keys") or cat.get("names") or []
    athletes = cat.get("athletes") or []
    idx = _stat_col_index(labels, keys, *score_names)
    if not athletes:
        return None, [], labels, keys, idx, 0.0
    best = athletes[0]
    best_n = -1.0
    if idx >= 0:
        for ath in athletes:
            stats = ath.get("stats") or []
            n = _stat_float(stats[idx] if idx < len(stats) else 0)
            if n > best_n:
                best_n = n
                best = ath
    else:
        best_n = 0.0
    return best, best.get("stats") or [], labels, keys, idx, best_n


def _postgame_td_bit(td):
    """'1TD' when the leader scored; omit 0 TD."""
    if _stat_float(td) <= 0:
        return ""
    compact = _stat_compact(td)
    return f"{compact}TD" if compact else ""


def _parse_postgame_leaders(boxscore_players, team_id, abbr, team_full):
    """Away/home crawl: PASS / RUSH / REC / SACKS / TACKLE leaders from boxscore.

    Passing always includes TD and INT (including zero). Rushing and receiving
    still omit a 0 TD.
    """
    nick = get_team_nickname(team_full) or ""
    tag = (NFL_CITY_ABBR.get(nick) or abbr or nick or "TEAM").upper()
    block = _boxscore_block(boxscore_players, team_id, abbr)
    sections = []
    if not block:
        return {"nick": nick, "tag": tag, "team_full": team_full or "", "sections": sections}

    passing = _boxscore_category(block, "passing")
    passer, stats, labels, keys, _idx, _n = _pick_boxscore_leader(
        passing, "YDS", "passingYards",
    )
    if passer:
        catt_raw = _stat_at(stats, labels, keys, "C/ATT", "CMP/ATT")
        catt, _att = _parse_catt(catt_raw) if catt_raw else ("", 0)
        if not catt:
            cmp_ = _stat_compact(_stat_at(stats, labels, keys, "CMP", "COMP", "C", "completions"))
            att = _stat_compact(_stat_at(stats, labels, keys, "ATT", "passingAttempts"))
            if cmp_ and att:
                catt = f"{cmp_}/{att}"
        yds = _stat_compact(_stat_at(stats, labels, keys, "YDS", "passingYards"))
        td = _stat_compact(_stat_at(
            stats, labels, keys, "TD", "passingTouchdowns",
        )) or "0"
        inter = _stat_compact(_stat_at(
            stats, labels, keys, "INT", "interceptions", "passingInterceptions",
        )) or "0"
        bits = []
        if catt:
            bits.append(catt)
        if yds:
            bits.append(f"{yds}YDS")
        # Always show TD and INT for the passer, including zero, matching the
        # under-name QB line (#16 Lawrence 20/33 182 YDS, 3 TD, 1 INT).
        bits.append(f"{td}TD")
        bits.append(f"{inter}INT")
        sections.append((f"{tag} PASS", _postgame_player_clause(passer, bits)))

    rushing = _boxscore_category(block, "rushing")
    rusher, stats, labels, keys, _idx, _n = _pick_boxscore_leader(
        rushing, "YDS", "rushingYards",
    )
    if rusher:
        car = _stat_compact(_stat_at(stats, labels, keys, "CAR", "ATT", "rushingAttempts"))
        yds = _stat_compact(_stat_at(stats, labels, keys, "YDS", "rushingYards"))
        td = _stat_compact(_stat_at(stats, labels, keys, "TD", "rushingTouchdowns"))
        bits = []
        if car:
            bits.append(f"{car}CAR")
        if yds:
            bits.append(f"{yds}YDS")
        td_bit = _postgame_td_bit(td)
        if td_bit:
            bits.append(td_bit)
        sections.append(("RUSH", _postgame_player_clause(rusher, bits)))

    receiving = _boxscore_category(block, "receiving")
    recvr, stats, labels, keys, _idx, _n = _pick_boxscore_leader(
        receiving, "YDS", "receivingYards",
    )
    if recvr:
        rec = _stat_compact(_stat_at(stats, labels, keys, "REC", "receptions"))
        yds = _stat_compact(_stat_at(stats, labels, keys, "YDS", "receivingYards"))
        td = _stat_compact(_stat_at(stats, labels, keys, "TD", "receivingTouchdowns"))
        bits = []
        if rec:
            bits.append(f"{rec}REC")
        if yds:
            bits.append(f"{yds}YDS")
        td_bit = _postgame_td_bit(td)
        if td_bit:
            bits.append(td_bit)
        sections.append(("REC", _postgame_player_clause(recvr, bits)))

    defense = _boxscore_category(block, "defensive", "defense")
    sacker, stats, labels, keys, _idx, sacks_n = _pick_boxscore_leader(
        defense, "SACKS", "SACK", "sacks",
    )
    if sacker and sacks_n > 0:
        sck = _stat_compact(_stat_at(stats, labels, keys, "SACKS", "SACK", "sacks"))
        if sck:
            sections.append(("SACKS", _postgame_player_clause(sacker, [f"{sck}SCK"])))

    tackler, stats, labels, keys, _idx, tck_n = _pick_boxscore_leader(
        defense, "TOT", "TOTAL", "totalTackles", "SOLO",
    )
    if tackler and tck_n > 0:
        tck = _stat_compact(_stat_at(stats, labels, keys, "TOT", "TOTAL", "totalTackles", "SOLO"))
        if tck:
            sections.append(("TACKLE", _postgame_player_clause(tackler, [f"{tck}TCK"])))

    return {"nick": nick, "tag": tag, "team_full": team_full or "", "sections": sections}


def _parse_season_leader_display(display_value):
    """Parse ESPN season leader text like '40/60, 582 YDS, 5 TD, 3 INT'."""
    text = (display_value or "").strip()
    completes, attempts, yds, td, inter = "", 0, "0", "0", "0"
    if not text:
        return completes, attempts, yds, td, inter
    # C/ATT at start
    m = re.match(r"^(\d+)\s*[/-]\s*(\d+)\s*,?\s*(.*)$", text)
    rest = text
    if m:
        completes = f"{m.group(1)}/{m.group(2)}"
        attempts = int(m.group(2))
        rest = m.group(3)
    y = re.search(r"([\d,]+)\s*YDS", rest, re.I)
    if y:
        yds = y.group(1).replace(",", "")
    t = re.search(r"(\d+)\s*TD", rest, re.I)
    if t:
        td = t.group(1)
    i = re.search(r"(\d+)\s*INT", rest, re.I)
    if i:
        inter = i.group(1)
    return completes, attempts, yds, td, inter


def _season_qbs_from_competitors(comp, team_id):
    """Pregame: season passing line from each competitor's passingLeader."""
    qbs = []
    for c in comp.get("competitors") or []:
        tid = str((c.get("team") or {}).get("id") or c.get("id") or "")
        if team_id and tid != str(team_id):
            continue
        for cat in c.get("leaders") or []:
            name = (cat.get("name") or "").lower()
            if name not in ("passingleader", "passingyards", "passing"):
                continue
            for lead in cat.get("leaders") or []:
                completes, attempts, yds, td, inter = _parse_season_leader_display(
                    lead.get("displayValue") or ""
                )
                # Season threshold: prefer real attempts; if missing C/ATT but has yards, keep
                if attempts and attempts < QB_MIN_ATTEMPTS:
                    continue
                if not attempts and not yds:
                    continue
                athlete = lead.get("athlete") or {}
                last = _qb_last_name(athlete)
                jersey = _athlete_jersey(athlete)
                segs = _qb_line_segments(last, yds, td, inter, jersey, completes)
                qbs.append({
                    "name": last,
                    "jersey": jersey,
                    "line": _format_qb_line(last, yds, td, inter, jersey, completes),
                    "segments": segs,
                    "attempts": attempts or QB_MIN_ATTEMPTS,
                    "scope": "season",
                })
    return qbs


def _situation_fields(situation, status_type):
    """Extract down/distance, ball-on, last play, possession from ESPN situation."""
    out = {
        "down_distance": "",
        "ball_on": "",
        "last_play": "",
        "last_play_id": "",
        "possession_id": "",
        "clock": "",
        "period": "",
        "away_timeouts": None,
        "home_timeouts": None,
        "is_red_zone": False,
        "is_fourth_down": False,
    }
    if not situation:
        return out
    dd = (situation.get("downDistanceText")
          or situation.get("shortDownDistanceText")
          or "")
    if not _clean_down_distance(dd):
        down = situation.get("down")
        dist = situation.get("distance")
        ordinal = _ordinal_down(down)
        try:
            dist_n = int(dist)
        except (TypeError, ValueError):
            dist_n = 0
        dd = f"{ordinal} & {dist_n}" if ordinal and dist_n > 0 else ""
    out["down_distance"] = _clean_down_distance(dd)
    out["is_red_zone"] = _as_bool(situation.get("isRedZone"))
    out["is_fourth_down"] = _is_fourth_down(situation, out["down_distance"] or dd)

    # Raw yard spot ("NYG 45"); the card composes "2nd & 22 on NYG 45".
    out["ball_on"] = (situation.get("possessionText") or "").strip()
    out["possession_id"] = str(situation.get("possession") or "")
    out["away_timeouts"] = _timeout_remaining(situation.get("awayTimeouts"))
    out["home_timeouts"] = _timeout_remaining(situation.get("homeTimeouts"))

    last = situation.get("lastPlay") or {}
    if isinstance(last, dict):
        out["last_play"] = (last.get("text") or last.get("description") or "").strip()
        out["last_play_id"] = str(last.get("id") or "")
    elif isinstance(last, str):
        out["last_play"] = last.strip()

    # Clock / period from status when available
    detail = (status_type or {}).get("shortDetail") or (status_type or {}).get("detail") or ""
    out["clock"] = detail
    return out


def _live_situation_line(down, ball_on):
    """Down and spot for the live center, e.g. '2nd & 22 on NYG 45'.

    ESPN downDistanceText often already ends with 'at NYG 47'. Drop that
    clause and keep the 'on NYG 47' spot.
    """
    down = (down or "").strip()
    spot = (ball_on or "").strip()
    if spot.lower().startswith("ball on "):
        spot = spot[8:].strip()
    if down and spot:
        down = re.sub(r"\s+at\s+.+$", "", down, count=1, flags=re.IGNORECASE).strip()
        return f"{down} on {spot}" if down else f"on {spot}"
    if down:
        return down
    if spot:
        return f"on {spot}"
    return ""


def _last_play_from_drives(summary):
    drives = (summary or {}).get("drives") or {}
    current = drives.get("current")
    previous = drives.get("previous") or []
    for drive in ([current] if current else []) + list(reversed(previous)):
        if not drive:
            continue
        plays = drive.get("plays") or []
        for play in reversed(plays):
            text = (play.get("text") or "").strip()
            if text and text.upper() not in ("END GAME", "END OF GAME", "END QUARTER", "END OF QUARTER"):
                return text
    return ""


def _short_player_name(full):
    """Surname (+ suffix) from a free-text player name in play descriptions."""
    return format_player_lastname(full)


def _extract_scoring_plays(summary):
    """Lightweight list from ESPN summary.scoringPlays for alert detection."""
    out = []
    for sp in (summary or {}).get("scoringPlays") or []:
        pid = str(sp.get("id") or "").strip()
        if not pid:
            continue
        team = sp.get("team") or {}
        out.append({
            "id": pid,
            "text": (sp.get("text") or "").strip(),
            "type_text": ((sp.get("type") or {}).get("text") or "").strip(),
            "scoring_name": ((sp.get("scoringType") or {}).get("name") or "").strip(),
            "team_id": str(team.get("id") or ""),
            "team_full": team.get("displayName") or "",
            "team_abbr": team.get("abbreviation") or "",
        })
    return out


_BIG_PLAY_YARDS = 20


def _compact_espn_play(raw):
    """Play text, down, yards, and type from an ESPN drive or lastPlay object."""
    if not isinstance(raw, dict):
        return None
    pid = str(raw.get("id") or "").strip()
    if not pid:
        return None
    ptype = raw.get("type") if isinstance(raw.get("type"), dict) else {}
    start = raw.get("start") if isinstance(raw.get("start"), dict) else {}
    end = raw.get("end") if isinstance(raw.get("end"), dict) else {}
    team = raw.get("team") if isinstance(raw.get("team"), dict) else {}
    start_team = start.get("team") if isinstance(start.get("team"), dict) else {}
    end_team = end.get("team") if isinstance(end.get("team"), dict) else {}
    yards = raw.get("statYardage")
    if yards is None:
        yards = raw.get("yards")
    try:
        yards = int(yards) if yards is not None and yards != "" else None
    except (TypeError, ValueError):
        yards = None
    down = start.get("down")
    try:
        down = int(down) if down is not None and down != "" else None
    except (TypeError, ValueError):
        down = None
    try:
        score_value = int(raw.get("scoreValue") or 0)
    except (TypeError, ValueError):
        score_value = 0
    end_down = _ordinal_down(end.get("down"))
    end_dd = (end.get("downDistanceText") or end.get("shortDownDistanceText") or "").strip()
    try:
        yte = end.get("yardsToEndzone")
        yte = int(yte) if yte is not None and yte != "" else None
    except (TypeError, ValueError):
        yte = None
    away_score = raw.get("awayScore")
    home_score = raw.get("homeScore")
    return {
        "id": pid,
        "text": (raw.get("text") or "").strip(),
        "type_text": (ptype.get("text") or "").strip(),
        "type_abbr": (ptype.get("abbreviation") or "").strip(),
        "down": down,
        "yards": yards,
        "scoring": _as_bool(raw.get("scoringPlay")),
        "score_value": score_value,
        "team_id": str(team.get("id") or ""),
        "start_team_id": str(start_team.get("id") or ""),
        "end_team_id": str(end_team.get("id") or ""),
        "end_down": end_dd,
        "end_spot": (end.get("possessionText") or "").strip(),
        "end_fourth": end_down == "4th" or (end_dd or "").lower().startswith("4th"),
        "end_red_zone": (yte is not None and 0 <= yte <= 20),
        "end_yards_known": yte is not None,
        "clock_detail": _play_clock_detail(raw),
        "away_score": None if away_score is None or away_score == "" else str(away_score),
        "home_score": None if home_score is None or home_score == "" else str(home_score),
    }


def _extract_drive_plays(summary, situation=None):
    """Every play id on the summary drives, plus situation.lastPlay if new."""
    out = []
    seen = set()

    def add(raw):
        play = _compact_espn_play(raw)
        if not play or play["id"] in seen:
            return
        seen.add(play["id"])
        out.append(play)

    drives = (summary or {}).get("drives") or {}
    current = drives.get("current") if isinstance(drives, dict) else None
    previous = drives.get("previous") if isinstance(drives, dict) else None
    ordered = list(previous or [])
    if isinstance(current, dict):
        ordered.append(current)
    for drive in ordered:
        if not isinstance(drive, dict):
            continue
        for raw in drive.get("plays") or []:
            add(raw)
    last = situation.get("lastPlay") if isinstance(situation, dict) else None
    if isinstance(last, dict):
        add(last)
    return out


def _play_type_blob(play):
    return f"{play.get('type_text') or ''} {play.get('type_abbr') or ''}".lower()


def _gain_yards(play):
    yards = play.get("yards")
    if isinstance(yards, int):
        return yards
    match = re.search(r"\bfor\s+(-?\d+)\s+yards?\b", play.get("text") or "", re.I)
    if match:
        return int(match.group(1))
    return None


def _nick_for_team_id(game, team_id):
    tid = str(team_id or "")
    if not tid:
        return ""
    if tid == str(game.get("away_id") or ""):
        return get_team_nickname(game.get("away_name") or "") or ""
    if tid == str(game.get("home_id") or ""):
        return get_team_nickname(game.get("home_name") or "") or ""
    return ""


def _side_abbr_for_nick(game, nick):
    if not nick:
        return ""
    away = get_team_nickname(game.get("away_name") or "") or ""
    home = get_team_nickname(game.get("home_name") or "") or ""
    if nick.lower() == away.lower():
        return (game.get("away_abbr") or "").upper()
    if nick.lower() == home.lower():
        return (game.get("home_abbr") or "").upper()
    return ""


def _other_nick(game, nick):
    away = get_team_nickname(game.get("away_name") or "") or ""
    home = get_team_nickname(game.get("home_name") or "") or ""
    if nick and away and nick.lower() == away.lower():
        return home
    if nick and home and nick.lower() == home.lower():
        return away
    return ""


def _nick_in_follow(nick, follow_set):
    return bool(nick) and nick.lower() in follow_set


def _is_punt_or_field_goal(play):
    blob = _play_type_blob(play)
    text = (play.get("text") or "").lower()
    if "punt" in blob or "field goal" in blob:
        return True
    if not blob.strip() and ("field goal" in text or re.search(r"\bpunts?\b", text)):
        return True
    return False


def _is_non_scrimmage(play):
    """Punts, kicks, and clock stoppages — not a 4th-down try or offensive gain."""
    if _is_punt_or_field_goal(play):
        return True
    blob = _play_type_blob(play)
    return any(
        key in blob
        for key in (
            "kickoff",
            "extra point",
            "extra-point",
            "two-point",
            "two point",
            "timeout",
            "end of quarter",
            "end of half",
            "end of game",
            "coin toss",
        )
    )


def _is_interception_play(play):
    blob = _play_type_blob(play)
    if "penalty" in blob or "interference" in blob:
        return False
    if "interception" in blob:
        return True
    return bool(re.search(r"\bintercepted\b", play.get("text") or "", re.I))


def _is_lost_fumble_play(play, offense_abbr=""):
    """Opponent recovered the ball. Own recoveries are not turnovers."""
    blob = _play_type_blob(play)
    text = play.get("text") or ""
    low = text.lower()
    if "fumble recovery (own)" in blob or "own recovery" in blob:
        return False
    if "fumble recovery (opponent)" in blob or "fumble return" in blob:
        return True
    if "fumble" in blob and "opponent" in blob:
        return True
    if not re.search(r"\bfumbles\b", text, re.I):
        return False
    match = re.search(r"recovered by\s+([A-Za-z]{2,3})-", text, re.I)
    if not match:
        return False
    abbr = match.group(1).upper()
    if offense_abbr and abbr == offense_abbr.upper():
        return False
    if re.search(r"\band recovers\b", low) and not match:
        return False
    return True


def _drive_play_is_scoring(play, scoring_ids):
    pid = str(play.get("id") or "")
    if pid and pid in scoring_ids:
        return True
    if play.get("scoring"):
        return True
    if int(play.get("score_value") or 0) > 0:
        return True
    blob = _play_type_blob(play)
    text = (play.get("text") or "").lower()
    if "touchdown" in blob or re.search(r"\btouchdown\b", text):
        return True
    if "safety" == blob.strip() or blob.startswith("safety "):
        return True
    if (
        "field goal" in blob
        and "miss" not in blob
        and "block" not in blob
        and "no good" not in text
        and ("good" in blob or "is good" in text)
    ):
        return True
    return False


def _is_fourth_down_scrimmage(play):
    """A snap on 4th down. Punts and field goals are not tries."""
    if play.get("down") != 4:
        return False
    if _is_non_scrimmage(play):
        return False
    blob = _play_type_blob(play)
    text = (play.get("text") or "").lower()
    if "kneel" in text or "spike" in text:
        return False
    if "penalty" in blob and not any(k in blob for k in ("pass", "rush", "sack")):
        return False
    abbr = (play.get("type_abbr") or "").lower()
    if abbr in ("rec", "rush", "run", "pass", "sack", "int", "fum"):
        return True
    if any(k in blob for k in ("pass", "rush", "sack", "scramble", "fumble")):
        return True
    return bool(re.search(r"\b(pass|rush|sacked|scramble)\b", text))


def _is_long_offensive_gain(play):
    """Non-scoring scrimmage gain of 20+ by the offense. Not returns or kicks."""
    if _is_non_scrimmage(play):
        return False
    blob = _play_type_blob(play)
    text = (play.get("text") or "").lower()
    if any(k in blob for k in ("interception", "fumble", "sack", "penalty", "kickoff", "punt")):
        return False
    if "kneel" in text or "spike" in text:
        return False
    abbr = (play.get("type_abbr") or "").lower()
    offensive = abbr in ("rec", "rush", "run") or any(
        k in blob for k in ("reception", "rush", "pass completion", "scramble")
    )
    if not offensive and "pass" in blob and "incomplet" not in blob:
        offensive = True
    if not offensive:
        return False
    yards = _gain_yards(play)
    return yards is not None and yards >= _BIG_PLAY_YARDS


def _short_play_detail(nick, play):
    text = re.sub(r"\s+", " ", (play.get("text") or "")).strip()
    if len(text) > 96:
        text = text[:93].rstrip() + "..."
    if text:
        return f"{nick}: {text}"
    return nick


def _full_name_for_nick(game, nick):
    for side in ("away", "home"):
        full = game.get(f"{side}_name") or ""
        if nick and (get_team_nickname(full) or "").lower() == nick.lower():
            return full
    return nick


def _classify_big_play(game, play, follow_set, scoring_ids):
    """One banner category for a followed team, or None.

    Scoring plays are left to the scoring banner. Priority is turnover,
    then a 4th-down scrimmage try, then a 20+ yard offensive gain.
    """
    if _drive_play_is_scoring(play, scoring_ids):
        return None
    follow_set = {str(n).lower() for n in (follow_set or [])}
    if not follow_set:
        return None
    offense = _nick_for_team_id(game, play.get("start_team_id"))
    end_nick = _nick_for_team_id(game, play.get("end_team_id"))
    play_nick = _nick_for_team_id(game, play.get("team_id"))
    taker = ""
    if end_nick and (not offense or end_nick.lower() != offense.lower()):
        taker = end_nick
    elif play_nick and (not offense or play_nick.lower() != offense.lower()):
        taker = play_nick

    nick = ""
    word = ""
    if _is_interception_play(play):
        word = "INTERCEPTION"
    elif _is_lost_fumble_play(play, _side_abbr_for_nick(game, offense)):
        word = "FUMBLE"
    if word:
        if _nick_in_follow(taker, follow_set):
            nick = taker
        elif _nick_in_follow(offense, follow_set):
            nick = offense
        if nick:
            return (nick, f"{nick.upper()} {word}!", _short_play_detail(nick, play))

    if _is_fourth_down_scrimmage(play):
        if _nick_in_follow(offense, follow_set):
            nick = offense
        else:
            other = _other_nick(game, offense) if offense else ""
            if _nick_in_follow(other, follow_set):
                nick = other
            elif not offense:
                away = get_team_nickname(game.get("away_name") or "") or ""
                home = get_team_nickname(game.get("home_name") or "") or ""
                if _nick_in_follow(away, follow_set):
                    nick = away
                elif _nick_in_follow(home, follow_set):
                    nick = home
        if nick:
            return (nick, f"{nick.upper()} FOURTH DOWN!", _short_play_detail(nick, play))

    if _is_long_offensive_gain(play) and _nick_in_follow(offense, follow_set):
        return (
            offense,
            f"{offense.upper()} BIG PLAY!",
            _short_play_detail(offense, play),
        )
    return None


def _scoring_alert_team_label(play, team_label):
    """Nickname casing for scoring flash (Giants, not GIANTS)."""
    label = (team_label or "TEAM").strip()
    if label:
        label = label[0].upper() + label[1:] if len(label) > 1 else label.upper()
    return get_team_nickname(play.get("team_full") or "") or label


def _is_touchdown_play(play):
    """True when a scoring play is a touchdown (not FG / PAT / safety / 2pt)."""
    raw = play.get("text") or ""
    type_text = (play.get("type_text") or "").lower()
    scoring = (play.get("scoring_name") or "").lower()
    main = re.sub(r"\s*\([^)]*\)\s*$", "", raw).strip() or raw
    if "field goal" in type_text or scoring in ("field-goal", "fieldgoal"):
        return False
    if "safety" in type_text or scoring == "safety":
        return False
    if "two-point" in type_text or "two point" in main.lower() or scoring in (
        "two-point-conversion", "2pt",
    ):
        return False
    if "extra point" in type_text or scoring in ("extra-point", "pat"):
        return False
    if scoring == "touchdown" or "touchdown" in type_text:
        return True
    if "pass" in type_text or "rush" in type_text:
        return True
    if re.search(r"\bpass from\b", main, re.I) or re.search(r"\bRush\b", main):
        return True
    return False


def format_scoring_alert_headline(play, team_label):
    """Short all-caps hold line, e.g. 'GIANTS TOUCHDOWN!'."""
    nick = _scoring_alert_team_label(play, team_label).upper()
    raw = play.get("text") or ""
    type_text = (play.get("type_text") or "").lower()
    scoring = (play.get("scoring_name") or "").lower()
    main = re.sub(r"\s*\([^)]*\)\s*$", "", raw).strip() or raw

    if "field goal" in type_text or scoring in ("field-goal", "fieldgoal"):
        return f"{nick} FIELD GOAL!"
    if "safety" in type_text or scoring == "safety":
        return f"{nick} SAFETY!"
    if "two-point" in type_text or "two point" in main.lower() or scoring in (
        "two-point-conversion", "2pt",
    ):
        return f"{nick} TWO-POINT!"
    if "extra point" in type_text or scoring in ("extra-point", "pat"):
        return f"{nick} EXTRA POINT!"
    if _is_touchdown_play(play):
        return f"{nick} TOUCHDOWN!"
    return f"{nick} SCORE!"


_TD_MUSIC_ORDER = None  # nicknames with a clip on disk (timestamps order preferred)
_TD_MUSIC_PATHS = None  # nick.lower() -> absolute clip path


def _load_td_music_clips():
    """Map team nick → audio/td/{Nick}.mp3; order from timestamps.txt when present."""
    global _TD_MUSIC_ORDER, _TD_MUSIC_PATHS
    if _TD_MUSIC_PATHS is not None:
        return _TD_MUSIC_PATHS
    paths = {}
    order = []
    # Prefer timestamps.txt order (same nicknames used when the mashup was split).
    if os.path.isfile(TD_TIMESTAMPS_PATH):
        try:
            with open(TD_TIMESTAMPS_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    m = re.match(r"^(\d+):(\d+)\s+(.+)$", line)
                    if not m:
                        continue
                    full = m.group(3).strip()
                    nick = get_team_nickname(full) or full.split()[-1]
                    if nick and nick not in order:
                        order.append(nick)
        except Exception as e:
            print(f"[NFL-TCKR] TD timestamps load failed: {e}")
    # Resolve clips on disk (case-insensitive match on Windows).
    if os.path.isdir(TD_CLIPS_DIR):
        on_disk = {}
        for name in os.listdir(TD_CLIPS_DIR):
            if name.lower().endswith(".mp3"):
                stem = name[:-4]
                on_disk[stem.lower()] = os.path.join(TD_CLIPS_DIR, name)
        for nick in order:
            p = on_disk.get(nick.lower())
            if p:
                paths[nick.lower()] = p
        # Any extra clips not listed in timestamps still playable / cycleable.
        for stem_l, p in sorted(on_disk.items()):
            if stem_l not in paths:
                # Restore display casing from filename stem.
                stem = os.path.splitext(os.path.basename(p))[0]
                paths[stem_l] = p
                order.append(stem)
    if not paths:
        print(f"[NFL-TCKR] TD clips missing under {TD_CLIPS_DIR}")
    _TD_MUSIC_PATHS = paths
    _TD_MUSIC_ORDER = [n for n in order if n.lower() in paths]
    return paths


def _td_music_team_order():
    """Team nicknames with clips (for A test cycle)."""
    _load_td_music_clips()
    return list(_TD_MUSIC_ORDER or [])


def _td_music_clip_path(nick):
    """Built-in audio/td/{Nick}.mp3, or None when that file is not on disk."""
    paths = _load_td_music_clips()
    return paths.get((nick or "").strip().lower())


def _builtin_td_display_path(nick):
    found = _td_music_clip_path(nick)
    if found:
        return found
    return os.path.join(TD_CLIPS_DIR, f"{nick}.mp3")


def _custom_td_sound_path(nick, files):
    """Stored custom path for nick, even if the file is missing. Empty if unset."""
    if not isinstance(files, dict):
        return ""
    nick = (nick or "").strip()
    if nick in files:
        return str(files.get(nick) or "").strip()
    for key, val in files.items():
        if str(key or "").strip().lower() == nick.lower():
            return str(val or "").strip()
    return ""


def _resolve_td_music_path(nick, settings=None, custom_files=None):
    """Custom file when it is set and exists; otherwise the built-in mp3."""
    if custom_files is None:
        settings = settings if settings is not None else get_settings()
        custom_files = settings.get("td_sound_files") or {}
    custom = _custom_td_sound_path(nick, custom_files)
    if custom and os.path.isfile(custom):
        return custom
    return _td_music_clip_path(nick) or ""


def _mci_send(cmd, quiet_errors=None):
    """Windows MCI command. Returns (error_code, return_string).

    quiet_errors: optional set of MCI error codes to suppress (e.g. 263 = not open).
    """
    if sys.platform != "win32":
        return -1, ""
    quiet_errors = quiet_errors or set()
    buf = ctypes.create_unicode_buffer(512)
    err = ctypes.windll.winmm.mciSendStringW(str(cmd), buf, 511, 0)
    if err and err not in quiet_errors:
        err_buf = ctypes.create_unicode_buffer(128)
        try:
            ctypes.windll.winmm.mciGetErrorStringW(err, err_buf, 127)
            detail = err_buf.value
        except Exception:
            detail = ""
        print(f"[NFL-TCKR] MCI err={err} {detail} :: {cmd[:100]}")
    return err, buf.value


def format_scoring_alert_message(play, team_label):
    """Detail flash text, e.g. 'Giants Score: Scattebo 22 YD Run Touchdown!'."""
    label = _scoring_alert_team_label(play, team_label)

    raw = play.get("text") or ""
    type_text = (play.get("type_text") or "").lower()
    scoring = (play.get("scoring_name") or "").lower()
    main = re.sub(r"\s*\([^)]*\)\s*$", "", raw).strip() or raw

    if "field goal" in type_text or scoring in ("field-goal", "fieldgoal"):
        m = re.match(r"^(.+?)\s+(\d+)\s*Yds?\s+Field Goal", main, re.I)
        if m:
            return (
                f"{label} Score: {_short_player_name(m.group(1))} "
                f"{m.group(2)} YD Field Goal!"
            )
        return f"{label} Score: FIELD GOAL {main}"

    if "pass" in type_text or re.search(r"\bpass from\b", main, re.I):
        m = re.match(r"^(.+?)\s+(\d+)\s*Yds?\s+pass\s+from\s+(.+)$", main, re.I)
        if m:
            return (
                f"{label} Score: {_short_player_name(m.group(1))} "
                f"{m.group(2)} YD Pass Touchdown!"
            )
        return f"{label} Score: PASS {main} Touchdown!"

    if "rush" in type_text or re.search(r"\bRush\b", main):
        m = re.match(r"^(.+?)\s+(\d+)\s*Yds?\s+Rush", main, re.I)
        if m:
            return (
                f"{label} Score: {_short_player_name(m.group(1))} "
                f"{m.group(2)} YD Run Touchdown!"
            )
        return f"{label} Score: RUN {main} Touchdown!"

    if "safety" in type_text or scoring == "safety":
        return f"{label} Score: SAFETY"

    if "two-point" in type_text or "two point" in main.lower() or scoring in (
        "two-point-conversion", "2pt",
    ):
        return f"{label} Score: 2PT {main}"

    if "extra point" in type_text or scoring in ("extra-point", "pat"):
        m = re.match(r"^(.+?)\s+Kick$", main, re.I)
        if m:
            return f"{label} Score: XP {_short_player_name(m.group(1))}"
        return f"{label} Score: XP {main}"

    if scoring == "touchdown" or "touchdown" in type_text:
        return f"{label} Score: {main} Touchdown!"

    return f"{label} Score: {main}"


def _parse_event(event, summary=None):
    comp = (event.get("competitions") or [{}])[0]
    status = event.get("status") or comp.get("status") or {}
    stype = status.get("type") or {}
    state = stype.get("state") or "pre"  # pre / in / post
    status_name = stype.get("description") or stype.get("name") or state

    away = home = None
    for c in comp.get("competitors") or []:
        if c.get("homeAway") == "home":
            home = c
        else:
            away = c
    if not away or not home:
        return None

    def _team_bits(c):
        t = c.get("team") or {}
        loc = t.get("location") or ""
        name = t.get("name") or t.get("shortDisplayName") or ""
        full = t.get("displayName") or f"{loc} {name}".strip()
        # Scoreboard uses "records"; summary header uses "record".
        records = c.get("records") or c.get("record") or []
        rec = ""
        for r in records:
            if r.get("type") == "total" or r.get("name") == "overall":
                rec = r.get("summary") or r.get("displayValue") or ""
                break
        if not rec and records:
            rec = records[0].get("summary") or records[0].get("displayValue") or ""
        return {
            "id": str(t.get("id") or c.get("id") or ""),
            "abbr": t.get("abbreviation") or "",
            "full": full,
            "nick": name or get_team_nickname(full),
            "city": loc or get_team_city(full),
            "score": c.get("score") or "0",
            "record": rec,
            "lines": _competitor_lines(c),
        }

    a = _team_bits(away)
    h = _team_bits(home)
    board_situation = comp.get("situation") or {}
    situation = board_situation
    if summary:
        header_comps = ((summary.get("header") or {}).get("competitions") or [])
        if header_comps:
            hcomp = header_comps[0]
            # Header situation is often missing or empty on the summary.
            # Keep the scoreboard situation unless the summary one is real.
            hsit = hcomp.get("situation")
            if _situation_is_useful(hsit):
                situation = dict(hsit)
                for key in ("homeTimeouts", "awayTimeouts"):
                    if situation.get(key) is None and board_situation.get(key) is not None:
                        situation[key] = board_situation.get(key)
            # Summary header uses "record"; fill only when the board left it blank.
            for hc in hcomp.get("competitors") or []:
                bits = _team_bits(hc)
                if not bits["record"]:
                    continue
                if hc.get("homeAway") == "home":
                    if not h["record"]:
                        h["record"] = bits["record"]
                elif not a["record"]:
                    a["record"] = bits["record"]

    sit = _situation_fields(situation, stype)
    drives = (summary or {}).get("drives") if isinstance(summary, dict) else None
    play_list_complete = isinstance(drives, dict) and bool(
        drives.get("current") or drives.get("previous")
    )
    if play_list_complete:
        _fill_situation_from_play(sit, _last_drive_play_raw(summary))
    if not sit["last_play"] and summary:
        sit["last_play"] = _last_play_from_drives(summary)
    drive_summary = _drive_summary_line(summary) if summary else ""

    # For finals: no live situation rows (compact quarter digits under scores)
    if state == "post":
        sit["down_distance"] = ""
        sit["last_play"] = ""
        sit["ball_on"] = ""
        sit["possession_id"] = ""
        sit["away_timeouts"] = None
        sit["home_timeouts"] = None
        sit["is_red_zone"] = False
        sit["is_fourth_down"] = False
        drive_summary = ""

    # Kickoff time for scheduled. Non-today games also get a weekday so the
    # center can flip MON ↔ 8:15.
    start = comp.get("date") or event.get("date") or ""
    kickoff_local = ""
    kickoff_clock = ""
    kickoff_day = ""
    if start:
        try:
            # ESPN dates are ISO UTC
            dt = datetime.datetime.fromisoformat(start.replace("Z", "+00:00"))
            local = dt.astimezone()
            kickoff_local = local.strftime("%I:%M %p").lstrip("0")
            kickoff_clock = local.strftime("%I:%M").lstrip("0")
            if local.date() != datetime.datetime.now().astimezone().date():
                kickoff_day = local.strftime("%a").upper()
        except Exception:
            kickoff_local = stype.get("shortDetail") or ""

    # Pregame-only broadcast / spread / total (hidden once live or final)
    broadcast = _competition_broadcast(comp) if state == "pre" else ""
    spread = _competition_spread(comp) if state == "pre" else ""
    total = _competition_total(comp) if state == "pre" else ""

    # QB stats:
    #   live / final  → this game's boxscore passing (summary)
    #   pregame only  → season passingLeader on each competitor
    away_qbs = home_qbs = []
    if state in ("in", "post") and summary:
        players = (summary.get("boxscore") or {}).get("players") or []
        away_qbs = _parse_passing_athletes(players, a["id"])
        home_qbs = _parse_passing_athletes(players, h["id"])
    elif state == "pre":
        away_qbs = _season_qbs_from_competitors(comp, a["id"])
        home_qbs = _season_qbs_from_competitors(comp, h["id"])
        # Fallback: competition-level leaders if a side had none
        if not away_qbs or not home_qbs:
            for leader_cat in comp.get("leaders") or []:
                if (leader_cat.get("name") or "") != "passingYards":
                    continue
                for lead in leader_cat.get("leaders") or []:
                    ath = lead.get("athlete") or {}
                    team = lead.get("team") or {}
                    tid = str(team.get("id") or (ath.get("team") or {}).get("id") or "")
                    completes, attempts, yds, td, inter = _parse_season_leader_display(
                        lead.get("displayValue") or ""
                    )
                    if attempts and attempts < QB_MIN_ATTEMPTS:
                        continue
                    last = _qb_last_name(ath)
                    jersey = _athlete_jersey(ath)
                    segs = _qb_line_segments(last, yds, td, inter, jersey, completes)
                    entry = {
                        "name": last,
                        "jersey": jersey,
                        "line": _format_qb_line(last, yds, td, inter, jersey, completes),
                        "segments": segs,
                        "attempts": attempts or QB_MIN_ATTEMPTS,
                        "scope": "season",
                    }
                    if tid == a["id"] and not away_qbs:
                        away_qbs.append(entry)
                    elif tid == h["id"] and not home_qbs:
                        home_qbs.append(entry)

    scoring_plays = _extract_scoring_plays(summary) if summary else []
    drive_plays = _extract_drive_plays(summary, situation) if summary or situation else []

    away_post = {"nick": "", "team_full": "", "sections": []}
    home_post = {"nick": "", "team_full": "", "sections": []}
    if state == "post" and summary:
        players = (summary.get("boxscore") or {}).get("players") or []
        away_post = _parse_postgame_leaders(players, a["id"], a["abbr"], a["full"])
        home_post = _parse_postgame_leaders(players, h["id"], h["abbr"], h["full"])

    out = {
        "game_id": str(event.get("id") or comp.get("id") or ""),
        "state": state,  # pre / in / post
        "status": status_name,
        "status_detail": stype.get("shortDetail") or stype.get("detail") or "",
        "away_name": a["full"],
        "home_name": h["full"],
        "away_id": a["id"],
        "home_id": h["id"],
        "away_abbr": a["abbr"],
        "home_abbr": h["abbr"],
        "away_score": a["score"],
        "home_score": h["score"],
        "away_lines": a["lines"],
        "home_lines": h["lines"],
        "away_record": a["record"],
        "home_record": h["record"],
        "away_qbs": away_qbs,
        "home_qbs": home_qbs,
        "away_post": away_post,
        "home_post": home_post,
        "down_distance": sit["down_distance"],
        "ball_on": sit["ball_on"],
        "last_play": sit["last_play"],
        "last_play_id": sit.get("last_play_id") or "",
        "drive_summary": drive_summary,
        "possession_id": sit["possession_id"],
        "is_red_zone": bool(sit.get("is_red_zone")),
        "is_fourth_down": bool(sit.get("is_fourth_down")),
        "away_timeouts": sit["away_timeouts"],
        "home_timeouts": sit["home_timeouts"],
        "broadcast": broadcast,
        "spread": spread,
        "total": total,
        "kickoff": kickoff_local,
        "kickoff_clock": kickoff_clock,
        "kickoff_day": kickoff_day,
        "start": start,
        "scoring_plays": scoring_plays,
        "drive_plays": drive_plays,
        "play_list_complete": play_list_complete,
    }
    return _normalize_break_situation(out)


def _empty_post_leaders():
    return {"nick": "", "team_full": "", "sections": []}


def _test_game(
    *,
    game_id,
    state,
    away_name,
    home_name,
    away_id,
    home_id,
    away_abbr,
    home_abbr,
    away_score="0",
    home_score="0",
    away_lines=None,
    home_lines=None,
    away_record="",
    home_record="",
    status="Scheduled",
    status_detail="",
    down_distance="",
    ball_on="",
    last_play="",
    drive_summary="",
    possession_id="",
    is_red_zone=False,
    is_fourth_down=False,
    away_timeouts=None,
    home_timeouts=None,
    broadcast="",
    spread="",
    total="",
    kickoff="",
    kickoff_clock="",
    kickoff_day="",
    away_qbs=None,
    home_qbs=None,
    scoring_plays=None,
):
    """Normalized game dict matching `_parse_event` / `self.games` shape."""
    return {
        "game_id": str(game_id),
        "state": state,
        "status": status,
        "status_detail": status_detail,
        "away_name": away_name,
        "home_name": home_name,
        "away_id": str(away_id),
        "home_id": str(home_id),
        "away_abbr": away_abbr,
        "home_abbr": home_abbr,
        "away_score": str(away_score),
        "home_score": str(home_score),
        "away_lines": list(away_lines or []),
        "home_lines": list(home_lines or []),
        "away_record": away_record,
        "home_record": home_record,
        "away_qbs": list(away_qbs or []),
        "home_qbs": list(home_qbs or []),
        "away_post": _empty_post_leaders(),
        "home_post": _empty_post_leaders(),
        "down_distance": down_distance,
        "ball_on": ball_on,
        "last_play": last_play,
        "drive_summary": drive_summary,
        "possession_id": str(possession_id or ""),
        "is_red_zone": bool(is_red_zone),
        "is_fourth_down": bool(is_fourth_down),
        "away_timeouts": away_timeouts,
        "home_timeouts": home_timeouts,
        "broadcast": broadcast,
        "spread": spread,
        "total": total,
        "kickoff": kickoff,
        "kickoff_clock": kickoff_clock or (
            kickoff.split()[0] if kickoff else ""
        ),
        "kickoff_day": kickoff_day,
        "start": "",
        "scoring_plays": list(scoring_plays or []),
        "drive_plays": [],
    }


def build_test_games():
    """Fake slate for `-test` / `--test` — no ESPN. Same shape as fetch output."""
    # 1) Live red zone, 1st down, clock > 2:00, possession + timeouts
    rz = _test_game(
        game_id="test-rz",
        state="in",
        status="In Progress",
        status_detail="3:42 - 3rd",
        away_name="Kansas City Chiefs",
        home_name="Buffalo Bills",
        away_id="test-kc",
        home_id="test-buf",
        away_abbr="KC",
        home_abbr="BUF",
        away_score="17",
        home_score="20",
        away_lines=["7", "3", "7"],
        home_lines=["7", "7", "6"],
        down_distance="1st & Goal",
        ball_on="BUF 8",
        last_play="Mahomes pass complete to Kelce for 12 yards",
        possession_id="test-kc",
        is_red_zone=True,
        is_fourth_down=False,
        away_timeouts=2,
        home_timeouts=3,
        away_record="5-1",
        home_record="5-1",
    )
    # 2) Live 4th down under 2:00 (gold clock + gold down line)
    fd = _test_game(
        game_id="test-4th",
        state="in",
        status="In Progress",
        status_detail="1:45 - 4th",
        away_name="Philadelphia Eagles",
        home_name="Dallas Cowboys",
        away_id="test-phi",
        home_id="test-dal",
        away_abbr="PHI",
        home_abbr="DAL",
        away_score="24",
        home_score="21",
        away_lines=["7", "10", "0", "7"],
        home_lines=["0", "7", "7", "7"],
        down_distance="4th & 2",
        ball_on="DAL 38",
        last_play="Hurts rush for 3 yards to the DAL 38",
        possession_id="test-phi",
        is_red_zone=False,
        is_fourth_down=True,
        away_timeouts=1,
        home_timeouts=2,
        away_record="4-2",
        home_record="3-3",
    )
    # 3) Live midfield — last play + drive summary for both settings
    mid = _test_game(
        game_id="test-mid",
        state="in",
        status="In Progress",
        status_detail="8:15 - 2nd",
        away_name="Green Bay Packers",
        home_name="Detroit Lions",
        away_id="test-gb",
        home_id="test-det",
        away_abbr="GB",
        home_abbr="DET",
        away_score="14",
        home_score="10",
        away_lines=["7", "7"],
        home_lines=["3", "7"],
        down_distance="2nd & 7",
        ball_on="GB 45",
        last_play="Love pass incomplete intended for Doubs",
        drive_summary="12 plays, 75 yards",
        possession_id="test-gb",
        is_red_zone=False,
        is_fourth_down=False,
        away_timeouts=3,
        home_timeouts=3,
        away_record="4-2",
        home_record="5-1",
    )
    # 4) Final Q1–Q4 linescores (center table, no total column)
    fin = _test_game(
        game_id="test-final",
        state="post",
        status="Final",
        status_detail="Final",
        away_name="San Francisco 49ers",
        home_name="Seattle Seahawks",
        away_id="test-sf",
        home_id="test-sea",
        away_abbr="SF",
        home_abbr="SEA",
        away_score="28",
        home_score="24",
        away_lines=["7", "10", "3", "8"],
        home_lines=["0", "7", "10", "7"],
        away_record="5-2",
        home_record="4-3",
    )
    # 5) Final with OT period in linescores
    ot = _test_game(
        game_id="test-ot",
        state="post",
        status="Final/OT",
        status_detail="Final/OT",
        away_name="Baltimore Ravens",
        home_name="Pittsburgh Steelers",
        away_id="test-bal",
        home_id="test-pit",
        away_abbr="BAL",
        home_abbr="PIT",
        away_score="27",
        home_score="24",
        away_lines=["3", "7", "7", "7", "3"],
        home_lines=["7", "3", "7", "7", "0"],
        away_record="5-2",
        home_record="4-3",
    )
    # 6) Pregame today — kickoff only (no day flip)
    pre = _test_game(
        game_id="test-pre",
        state="pre",
        status="Scheduled",
        status_detail="4:25 PM",
        away_name="Miami Dolphins",
        home_name="New York Jets",
        away_id="test-mia",
        home_id="test-nyj",
        away_abbr="MIA",
        home_abbr="NYJ",
        away_record="4-1",
        home_record="3-2",
        kickoff="4:25 PM",
        kickoff_clock="4:25",
        broadcast="CBS",
        spread="NYJ -3.5",
        total="O/U 44.5",
    )
    # 7) Pregame another day — center flips MON ↔ 8:15; odds flip spread ↔ O/U
    pre_later = _test_game(
        game_id="test-pre-mon",
        state="pre",
        status="Scheduled",
        status_detail="Mon, 8:15 PM",
        away_name="Philadelphia Eagles",
        home_name="Dallas Cowboys",
        away_id="test-phi",
        home_id="test-dal",
        away_abbr="PHI",
        home_abbr="DAL",
        away_record="6-2",
        home_record="5-3",
        kickoff="8:15 PM",
        kickoff_clock="8:15",
        kickoff_day="MON",
        broadcast="ABC/ESPN",
        spread="PHI -3.0",
        total="O/U 47.5",
    )
    return [rz, fd, mid, fin, ot, pre, pre_later]


_TEST_PLAY_LINES = (
    "Pass complete for 8 yards to the stick",
    "Rush up the middle for 3 yards",
    "Incomplete pass broken up in coverage",
    "Screen pass for 12 yards and a first down",
    "Sack — loss of 6 yards",
    "Field goal is good from 41 yards",
)

_TEST_DOWN_CYCLE = (
    ("1st & 10", False),
    ("2nd & 7", False),
    ("3rd & 5", False),
    ("4th & 2", True),
)

_TEST_RZ_DOWN_CYCLE = (
    ("1st & Goal", False),
    ("2nd & Goal", False),
    ("3rd & 3", False),
    ("4th & 1", True),
)

_TEST_SPOTS = ("GB 45", "DET 48", "GB 38", "50", "DET 42", "GB 33")


def _advance_test_clock(status_detail, seconds=7):
    """Tick a live clock string like '3:42 - 3rd' down; wrap within the quarter."""
    text = (status_detail or "").strip()
    match = re.match(
        r"^(\d{1,2}):(\d{2})(\s*-\s*)(.+)$",
        text,
    )
    if not match:
        return text
    total = int(match.group(1)) * 60 + int(match.group(2))
    total = max(0, total - seconds)
    if total <= 0:
        # Keep a visible under-2:00 or mid-quarter clock so gold / blue still demo
        quarter = (match.group(4) or "").strip().lower()
        if quarter in ("2nd", "4th", "ot"):
            total = 95  # 1:35 — under two minutes
        else:
            total = 185  # 3:05 — over two minutes
    return f"{total // 60}:{total % 60:02d}{match.group(3)}{match.group(4)}"


def advance_test_games(games, tick):
    """Mutate live fake games in place for one -test timer tick. Returns games."""
    if not games:
        return games
    live = [g for g in games if g.get("state") == "in"]
    if not live:
        return games

    down_i = tick % len(_TEST_DOWN_CYCLE)
    rz_i = tick % len(_TEST_RZ_DOWN_CYCLE)
    play = _TEST_PLAY_LINES[tick % len(_TEST_PLAY_LINES)]
    spot = _TEST_SPOTS[tick % len(_TEST_SPOTS)]

    for g in live:
        g["status_detail"] = _advance_test_clock(g.get("status_detail") or "")
        gid = g.get("game_id")

        if gid == "test-rz":
            dd, is4 = _TEST_RZ_DOWN_CYCLE[rz_i]
            g["down_distance"] = dd
            g["is_fourth_down"] = is4
            # Toggle red zone every other down step so both colors show
            g["is_red_zone"] = (rz_i % 2 == 0) or not is4
            if is4:
                g["is_red_zone"] = False  # 4th-down gold wins; clear RZ for clarity
            yards = 9 - (rz_i % 4)
            g["ball_on"] = f"BUF {max(1, yards)}"
            g["last_play"] = play
            if tick % 5 == 0:
                # Swap possession occasionally
                aid, hid = g.get("away_id"), g.get("home_id")
                g["possession_id"] = hid if g.get("possession_id") == aid else aid

        elif gid == "test-4th":
            # Stay on 4th under 2:00 most ticks; briefly show other downs
            if tick % 6 == 0:
                dd, is4 = _TEST_DOWN_CYCLE[down_i]
                g["down_distance"] = dd
                g["is_fourth_down"] = is4
            else:
                g["down_distance"] = "4th & 2"
                g["is_fourth_down"] = True
            g["is_red_zone"] = False
            # Keep clock under 2:00 in 4th for gold clock demo
            if not _clock_under_two_minutes(g.get("status_detail") or ""):
                g["status_detail"] = "1:45 - 4th"
            g["ball_on"] = f"DAL {38 - (tick % 5)}"
            g["last_play"] = play
            if tick % 7 == 0:
                aid, hid = g.get("away_id"), g.get("home_id")
                g["possession_id"] = hid if g.get("possession_id") == aid else aid

        elif gid == "test-mid":
            dd, is4 = _TEST_DOWN_CYCLE[down_i]
            g["down_distance"] = dd
            g["is_fourth_down"] = is4
            g["is_red_zone"] = False
            g["ball_on"] = spot
            g["last_play"] = play
            plays_n = 8 + (tick % 8)
            yards_n = 35 + (tick * 5) % 50
            g["drive_summary"] = f"{plays_n} plays, {yards_n} yards"
            if tick % 6 == 0:
                aid, hid = g.get("away_id"), g.get("home_id")
                g["possession_id"] = hid if g.get("possession_id") == aid else aid
            # Occasional score bump + new scoring_play so the existing alert path can fire
            if tick > 0 and tick % 10 == 0:
                try:
                    home = int(g.get("home_score") or 0)
                except (TypeError, ValueError):
                    home = 0
                home += 7
                g["home_score"] = str(home)
                plays = list(g.get("scoring_plays") or [])
                pid = f"test-score-{tick}"
                plays.append({
                    "id": pid,
                    "text": "Amon-Ra St. Brown 15 Yd pass from Jared Goff",
                    "type_text": "Passing Touchdown",
                    "scoring_name": "touchdown",
                    "team_id": str(g.get("home_id") or ""),
                    "team_full": g.get("home_name") or "",
                    "team_abbr": g.get("home_abbr") or "",
                })
                g["scoring_plays"] = plays

    return games


def _empty_league_leaders():
    return {
        "week": None,
        "season_year": None,
        "weekly": {cat: [] for cat in _LEADER_CATS},
        "season": {cat: [] for cat in _LEADER_CATS},
    }


def _leader_show_allowed(mode, has_live):
    mode = str(mode or _LEADER_SHOW_OFF).strip().lower()
    if mode == _LEADER_SHOW_LIVE:
        return bool(has_live)
    if mode == _LEADER_SHOW_IDLE:
        return not bool(has_live)
    return False


def _leaders_wanted(settings):
    """True if any leaders scope might be shown (fetch even when currently idle/live gated)."""
    settings = settings or {}
    for prefix in ("weekly_leaders", "season_leaders"):
        mode = str(settings.get(f"{prefix}_mode") or _LEADER_SHOW_OFF)
        if mode in (_LEADER_SHOW_LIVE, _LEADER_SHOW_IDLE):
            if any(settings.get(f"{prefix}_{cat}", True) for cat in _LEADER_CATS):
                return True
    return False


def _parse_yards_sort_value(display_value, fallback=0.0):
    """Pull the primary yards number from ESPN leader display text."""
    text = str(display_value or "")
    m = re.search(r"([\d,]+)\s*YDS", text, re.IGNORECASE)
    if m:
        try:
            return float(m.group(1).replace(",", ""))
        except ValueError:
            pass
    try:
        return float(fallback)
    except (TypeError, ValueError):
        return 0.0


def _team_map_from_competitors(comp):
    """Map ESPN team id → (abbr, full display name)."""
    out = {}
    for c in comp.get("competitors") or []:
        team = c.get("team") or {}
        tid = str(team.get("id") or c.get("id") or "")
        if not tid:
            continue
        abbr = team.get("abbreviation") or ""
        full = team.get("displayName") or team.get("name") or abbr
        out[tid] = (abbr, full)
    return out


def _weekly_leaders_from_scoreboard(data, top_n=5):
    """Aggregate per-game competition leaders into week top-N PASS/RUSH/REC."""
    buckets = {cat: [] for cat in _LEADER_CATS}
    events = data.get("events") or []
    week = (data.get("week") or {}).get("number")
    year = (data.get("season") or {}).get("year")
    for e in events:
        # Pregame "leaders" are season lines — skip them for weekly tops.
        st = ((e.get("status") or {}).get("type") or {}).get("state")
        if st not in ("in", "post"):
            continue
        comp = (e.get("competitions") or [{}])[0]
        team_map = _team_map_from_competitors(comp)
        for cat_block in comp.get("leaders") or []:
            espn_name = (cat_block.get("name") or "").strip()
            cat = None
            for key, espn in _LEADER_CAT_ESPN.items():
                if espn_name == espn:
                    cat = key
                    break
            if not cat:
                continue
            for lead in cat_block.get("leaders") or []:
                ath = lead.get("athlete") or {}
                team_id = str(
                    (lead.get("team") or {}).get("id")
                    or (ath.get("team") or {}).get("id")
                    or ""
                )
                abbr, full = team_map.get(team_id, ("", ""))
                disp = lead.get("displayValue") or ""
                sort_v = _parse_yards_sort_value(disp, lead.get("value"))
                name = (
                    ath.get("shortName")
                    or ath.get("displayName")
                    or ath.get("fullName")
                    or "?"
                )
                buckets[cat].append(
                    {
                        "name": name,
                        "team_abbr": abbr,
                        "team_full": full,
                        "line": disp,
                        "sort_value": sort_v,
                        "athlete_id": str(ath.get("id") or ""),
                    }
                )
    # Dedupe by athlete (keep best yards), then take top_n
    for cat in _LEADER_CATS:
        best = {}
        for row in buckets[cat]:
            aid = row.get("athlete_id") or f"{row.get('name')}|{row.get('team_abbr')}"
            prev = best.get(aid)
            if prev is None or float(row.get("sort_value") or 0) > float(
                prev.get("sort_value") or 0
            ):
                best[aid] = row
        ranked = sorted(
            best.values(), key=lambda r: float(r.get("sort_value") or 0), reverse=True
        )[: max(1, int(top_n))]
        for i, row in enumerate(ranked, start=1):
            row["rank"] = i
        buckets[cat] = ranked
    return {"week": week, "season_year": year, "categories": buckets}


def _season_leaders_from_api(top_n=5):
    """Fetch ESPN season leaders (cached). Returns {cat: [rows...]}."""
    now = time.time()
    cached = _SEASON_LEADERS_CACHE.get("data")
    if (
        cached is not None
        and (now - float(_SEASON_LEADERS_CACHE.get("fetched_at") or 0))
        < _SEASON_LEADERS_TTL_SEC
    ):
        # Re-slice to requested top_n from cached full lists
        out = {}
        for cat in _LEADER_CATS:
            rows = list((cached.get(cat) or [])[: max(1, int(top_n))])
            for i, row in enumerate(rows, start=1):
                row = dict(row)
                row["rank"] = i
                rows[i - 1] = row
            out[cat] = rows
        return out, cached.get("_meta") or {}

    try:
        data = _http_get(ESPN_LEADERS)
    except Exception as e:
        print(f"[ESPN] leaders fetch failed: {e}")
        return {cat: [] for cat in _LEADER_CATS}, {}

    req = data.get("requestedSeason") or data.get("currentSeason") or {}
    meta = {
        "season_year": req.get("year"),
        "week": ((req.get("type") or {}).get("week") or {}).get("number"),
    }
    cats_json = ((data.get("leaders") or {}).get("categories")) or []
    parsed = {cat: [] for cat in _LEADER_CATS}
    for cat_block in cats_json:
        espn_name = (cat_block.get("name") or "").strip()
        cat = None
        for key, espn in _LEADER_CAT_ESPN.items():
            if espn_name == espn:
                cat = key
                break
        if not cat:
            continue
        rows = []
        for lead in (cat_block.get("leaders") or [])[:5]:
            ath = lead.get("athlete") or {}
            team = lead.get("team") or {}
            abbr = team.get("abbreviation") or ""
            full = team.get("displayName") or team.get("name") or abbr
            disp = lead.get("displayValue") or ""
            # Season API often returns bare yards; enrich label
            try:
                yds = int(float(lead.get("value") or _parse_yards_sort_value(disp)))
            except (TypeError, ValueError):
                yds = int(_parse_yards_sort_value(disp))
            if disp and "YDS" not in disp.upper():
                line = f"{yds} YDS"
            else:
                line = disp or f"{yds} YDS"
            name = (
                ath.get("shortName")
                or ath.get("displayName")
                or ath.get("fullName")
                or "?"
            )
            rows.append(
                {
                    "name": name,
                    "team_abbr": abbr,
                    "team_full": full,
                    "line": line,
                    "sort_value": float(yds),
                    "athlete_id": str(ath.get("id") or ""),
                }
            )
        parsed[cat] = rows

    store = {cat: list(rows) for cat, rows in parsed.items()}
    store["_meta"] = meta
    _SEASON_LEADERS_CACHE["data"] = store
    _SEASON_LEADERS_CACHE["fetched_at"] = now

    out = {}
    for cat in _LEADER_CATS:
        rows = list((parsed.get(cat) or [])[: max(1, int(top_n))])
        for i, row in enumerate(rows, start=1):
            row = dict(row)
            row["rank"] = i
            rows[i - 1] = row
        out[cat] = rows
    return out, meta


def _build_league_leaders(settings, scoreboard_data):
    """Build weekly + season leader tables according to settings."""
    settings = _normalize_leaders_settings(dict(settings or {}))
    result = _empty_league_leaders()
    if scoreboard_data:
        result["week"] = (scoreboard_data.get("week") or {}).get("number")
        result["season_year"] = (scoreboard_data.get("season") or {}).get("year")

    if not _leaders_wanted(settings):
        return result

    weekly_mode = settings.get("weekly_leaders_mode")
    if weekly_mode in (_LEADER_SHOW_LIVE, _LEADER_SHOW_IDLE) and scoreboard_data:
        top_n = int(settings.get("weekly_leaders_top_n", 3))
        weekly = _weekly_leaders_from_scoreboard(scoreboard_data, top_n=5)
        result["week"] = weekly.get("week") or result["week"]
        result["season_year"] = weekly.get("season_year") or result["season_year"]
        for cat in _LEADER_CATS:
            if settings.get(f"weekly_leaders_{cat}", True):
                result["weekly"][cat] = list(
                    (weekly.get("categories") or {}).get(cat) or []
                )[:top_n]

    season_mode = settings.get("season_leaders_mode")
    if season_mode in (_LEADER_SHOW_LIVE, _LEADER_SHOW_IDLE):
        top_n = int(settings.get("season_leaders_top_n", 3))
        season_rows, meta = _season_leaders_from_api(top_n=5)
        if meta.get("season_year") and not result["season_year"]:
            result["season_year"] = meta.get("season_year")
        if meta.get("week") and not result["week"]:
            result["week"] = meta.get("week")
        for cat in _LEADER_CATS:
            if settings.get(f"season_leaders_{cat}", True):
                result["season"][cat] = list(season_rows.get(cat) or [])[:top_n]
    return result


def _empty_standings():
    return {"divisions": []}


def _standings_stat(entry, *names):
    stats = entry.get("stats") or []
    by_name = {}
    for s in stats:
        if not isinstance(s, dict):
            continue
        key = (s.get("name") or s.get("abbreviation") or "").strip()
        if key:
            by_name[key] = s
    for name in names:
        s = by_name.get(name)
        if not s:
            continue
        val = s.get("displayValue")
        if val is None or val == "":
            val = s.get("summary")
        if val is None or val == "":
            continue
        return str(val)
    return ""


def _parse_standings_group(data, conference_hint=""):
    """Parse one ESPN standings group response into division dicts."""
    out = []
    for child in data.get("children") or []:
        label = (child.get("name") or child.get("abbreviation") or "").strip()
        if not label and conference_hint:
            label = conference_hint
        entries = []
        for entry in ((child.get("standings") or {}).get("entries") or []):
            team = entry.get("team") or {}
            abbr = (team.get("abbreviation") or "").strip()
            full = (
                team.get("displayName")
                or team.get("shortDisplayName")
                or team.get("name")
                or abbr
            )
            wins = _standings_stat(entry, "wins")
            losses = _standings_stat(entry, "losses")
            ties = _standings_stat(entry, "ties")
            if wins and losses:
                record = f"{wins}-{losses}"
                if ties and ties not in ("0", "0.0"):
                    record = f"{record}-{ties}"
            else:
                record = _standings_stat(entry, "overall", "summary") or ""
            streak = _standings_stat(entry, "streak")
            entries.append(
                {
                    "abbr": abbr,
                    "full": full,
                    "nick": get_team_nickname(full) or abbr,
                    "record": record,
                    "streak": streak,
                }
            )
        if entries:
            out.append({"label": label, "entries": entries})
    return out


def _fetch_division_standings():
    """AFC + NFC division standings (cached)."""
    now = time.time()
    cached = _STANDINGS_CACHE.get("data")
    if (
        cached is not None
        and (now - float(_STANDINGS_CACHE.get("fetched_at") or 0))
        < _STANDINGS_TTL_SEC
    ):
        return cached

    divisions = []
    for group in (_STANDINGS_GROUP_AFC, _STANDINGS_GROUP_NFC):
        try:
            data = _http_get(ESPN_STANDINGS, params={"group": group})
            divisions.extend(_parse_standings_group(data))
        except Exception as e:
            print(f"[ESPN] standings group={group} failed: {e}")
    result = {"divisions": divisions}
    if divisions:
        _STANDINGS_CACHE["data"] = result
        _STANDINGS_CACHE["fetched_at"] = now
    return result


def _build_standings_cards(settings, standings_data, has_live):
    """Division crawl cards when idle (no live) and setting enabled."""
    if has_live or not settings.get("standings_when_idle", True):
        return []
    divisions = list((standings_data or {}).get("divisions") or [])
    if not divisions:
        return []
    follow = _follow_nicks(settings)
    if follow:
        want = {_division_for_nick(n) for n in follow}
        want.discard("")
        if want:
            divisions = [d for d in divisions if (d.get("label") or "") in want]
    cards = []
    for div in divisions:
        label = (div.get("label") or "STANDINGS").upper()
        sections = []
        accent = ""
        for i, row in enumerate(div.get("entries") or []):
            abbr = row.get("abbr") or row.get("nick") or "?"
            record = row.get("record") or ""
            body = f"{abbr} {record}".strip() if record else abbr
            streak = row.get("streak") or ""
            if streak:
                body = f"{body} {streak}"
            sections.append((f"{i + 1}", body))
            if not accent:
                accent = row.get("full") or ""
        if not sections:
            continue
        cards.append(
            {
                "title": label,
                "sections": sections,
                "accent_team_full": accent,
                "fingerprint": tuple(
                    (
                        row.get("abbr"),
                        row.get("record"),
                        row.get("streak"),
                    )
                    for row in (div.get("entries") or [])
                ),
            }
        )
    return cards


def _next_kickoff_game(games):
    """Soonest pregame on the board (for empty-slate next-kickoff card)."""
    pres = [g for g in (games or []) if g.get("state") == "pre" and g.get("start")]
    if not pres:
        pres = [g for g in (games or []) if g.get("state") == "pre"]
    if not pres:
        return None

    def _key(g):
        return g.get("start") or ""

    return sorted(pres, key=_key)[0]


def _next_kickoff_card(game, rotate_index=0):
    """Thin crawl card: NEXT + day/time + matchup."""
    if not game:
        return None
    when = _pregame_kickoff_label(game, rotate_index) or (game.get("kickoff") or "")
    away = game.get("away_abbr") or get_team_nickname(game.get("away_name") or "")
    home = game.get("home_abbr") or get_team_nickname(game.get("home_name") or "")
    matchup = f"{away} @ {home}".strip(" @")
    sections = []
    if when:
        sections.append(("NEXT", when))
    if matchup:
        sections.append(("", matchup))
    if not sections:
        return None
    return {
        "title": "NEXT KICKOFF",
        "sections": sections,
        "accent_team_full": game.get("home_name") or game.get("away_name") or "",
        "fingerprint": (
            game.get("game_id"),
            when,
            matchup,
            game.get("kickoff_day"),
            game.get("kickoff"),
        ),
        "game_id": game.get("game_id") or "",
    }


def _event_state(event):
    return ((event.get("status") or {}).get("type") or {}).get("state") or ""


def _overlay_board_score(game, event):
    """Copy scoreboard score/lines onto a cached final without re-parsing it."""
    g = dict(game)
    comp = (event.get("competitions") or [{}])[0]
    for c in comp.get("competitors") or []:
        side = "home" if c.get("homeAway") == "home" else "away"
        if c.get("score") is not None:
            g[f"{side}_score"] = c.get("score") or "0"
        lines = _competitor_lines(c)
        if lines:
            g[f"{side}_lines"] = lines
    return g


def _fetch_summaries(event_ids):
    """Serial summary GETs. One worker so a scroll frame can run between parses."""
    summaries = {}
    if not event_ids:
        return summaries

    def _one(eid):
        try:
            data = _http_get(ESPN_SUMMARY, params={"event": eid})
            time.sleep(0)
            return eid, data
        except Exception as ex:
            print(f"[ESPN] summary {eid} failed: {ex}")
            return eid, None

    with ThreadPoolExecutor(max_workers=1) as pool:
        futs = [pool.submit(_one, eid) for eid in event_ids]
        for fut in as_completed(futs):
            eid, sm = fut.result()
            if sm:
                summaries[eid] = sm
    return summaries


def fetch_nfl_games(settings=None, on_live=None):
    """Fetch scoreboard; enrich in-progress (and finals) with summary for QB/last play.

    Live games are parsed from the scoreboard and handed to ``on_live`` before
    any summary or final-game work. Finals are downloaded once and the parsed
    card is reused.

    Returns (games, league_leaders, standings, next_kickoff).
    """
    settings = settings or get_settings()
    data = _http_get(ESPN_SCOREBOARD)
    events = data.get("events") or []
    if not events:
        standings = (
            _fetch_division_standings()
            if settings.get("standings_when_idle", True)
            else _empty_standings()
        )
        leaders = _build_league_leaders(settings, data if isinstance(data, dict) else {})
        return [], leaders, standings, None

    live_events = [e for e in events if _event_state(e) == "in"]
    post_events = [e for e in events if _event_state(e) == "post"]
    pre_events = [e for e in events if _event_state(e) not in ("in", "post")]
    live_only = bool(settings.get("live_games_only"))
    # While a live game is on a live-only slate, finals are not shown.
    skip_rest = live_only and bool(live_events)
    want_finals = (not skip_rest) and bool(settings.get("include_final_games", True))
    want_pre = not skip_rest

    # Scoreboard situation is enough for the clock and down. Do not wait on
    # the summary (its header situation is often empty) or on final games.
    live_games = []
    for e in live_events:
        g = _parse_event(e, None)
        if g:
            live_games.append(g)
    if on_live and live_games:
        try:
            on_live([dict(g) for g in live_games])
        except Exception as ex:
            _dbg(f"live apply failed: {ex}")

    need_summary = [str(e.get("id")) for e in live_events]
    if want_finals:
        with _FINAL_SUMMARY_LOCK:
            for e in post_events:
                eid = str(e.get("id"))
                if eid not in _FINAL_PARSED_CACHE and eid not in _FINAL_SUMMARY_CACHE:
                    need_summary.append(eid)
    summaries = _fetch_summaries(need_summary)

    refreshed = []
    for e in live_events:
        eid = str(e.get("id"))
        sm = summaries.get(eid)
        if not sm:
            prev = next((g for g in live_games if g.get("game_id") == eid), None)
            if prev:
                refreshed.append(prev)
                _dbg(f"parsed {_abbrev_game(prev)}")
            continue
        g = _parse_event(e, sm)
        if g:
            refreshed.append(g)
            _dbg(f"parsed {_abbrev_game(g)}")
    live_games = refreshed

    finals = []
    if want_finals:
        for e in post_events:
            eid = str(e.get("id"))
            with _FINAL_SUMMARY_LOCK:
                cached = _FINAL_PARSED_CACHE.get(eid)
            if cached is not None:
                finals.append(_overlay_board_score(cached, e))
                continue
            sm = summaries.get(eid)
            if sm is None:
                with _FINAL_SUMMARY_LOCK:
                    sm = _FINAL_SUMMARY_CACHE.get(eid)
            g = _parse_event(e, sm)
            if not g:
                continue
            if sm is not None:
                with _FINAL_SUMMARY_LOCK:
                    _FINAL_SUMMARY_CACHE[eid] = sm
                    _FINAL_PARSED_CACHE[eid] = g
            finals.append(g)
            _dbg(f"parsed {_abbrev_game(g)}")

    pres = []
    if want_pre:
        for e in pre_events:
            g = _parse_event(e, None)
            if g:
                pres.append(g)
                _dbg(f"parsed {_abbrev_game(g)}")

    # Standings cards are idle-only. Don't open that request ahead of a live card.
    if live_games or not settings.get("standings_when_idle", True):
        standings = _STANDINGS_CACHE.get("data") or _empty_standings()
    else:
        standings = _fetch_division_standings()
    leaders = _build_league_leaders(settings, data)
    catalog = live_games + finals + pres
    next_ko = _next_kickoff_game(catalog)
    if live_only and live_games:
        _dbg(f"slate: live_only → {len(live_games)} game(s)")
        return live_games, leaders, standings, next_ko
    out = list(live_games)
    if settings.get("include_final_games", True):
        out.extend(finals)
    if settings.get("include_scheduled_games", True):
        out.extend(pres)
    _dbg(
        f"slate: showing {len(out)}/{len(catalog)} "
        f"(pre={sum(1 for g in out if g['state']=='pre')} "
        f"in={sum(1 for g in out if g['state']=='in')} "
        f"post={sum(1 for g in out if g['state']=='post')})"
    )
    return out, leaders, standings, next_ko


def _pregame_kickoff_candidates(game):
    """Strings that may occupy the pregame kickoff slot (for stable width)."""
    day = (game.get("kickoff_day") or "").strip()
    clock = (game.get("kickoff_clock") or "").strip()
    full = (game.get("kickoff") or "").strip()
    if day and (clock or full):
        return [day, clock or full]
    if full:
        return [full]
    return []


def _pregame_kickoff_label(game, rotate_index=0):
    """Pregame center: kickoff time, or flip weekday ↔ clock when not today."""
    cands = _pregame_kickoff_candidates(game)
    if not cands:
        return ""
    if len(cands) == 1:
        return cands[0]
    return cands[int(rotate_index) % 2]


# ---------------------------------------------------------------------------
# Card rendering
# ---------------------------------------------------------------------------
def _fit_lines(text, metrics, max_w, max_lines=2):
    text = (text or "").strip()
    if not text:
        return []
    if metrics.horizontalAdvance(text) <= max_w:
        return [text]
    words = text.split()
    lines, cur = [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if metrics.horizontalAdvance(trial) <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = w
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    # Truncate last line if still too wide
    result = []
    for i, ln in enumerate(lines[:max_lines]):
        if metrics.horizontalAdvance(ln) <= max_w:
            result.append(ln)
        else:
            while ln and metrics.horizontalAdvance(ln + "…") > max_w:
                ln = ln[:-1]
            result.append((ln + "…") if ln else "")
    return [x for x in result if x]


def _pick_qb_entry(qbs, rotate_index):
    if not qbs:
        return None
    return qbs[rotate_index % len(qbs)]


def _pick_qb_line(qbs, rotate_index):
    entry = _pick_qb_entry(qbs, rotate_index)
    return entry["line"] if entry else ""


def _pick_qb_segments(qbs, rotate_index):
    entry = _pick_qb_entry(qbs, rotate_index)
    if not entry:
        return []
    segs = entry.get("segments")
    if segs:
        return segs
    line = entry.get("line") or ""
    return [(line, False)] if line else []


# ---------------------------------------------------------------------------
# Soft background glow (bloom behind content — not edge thickening)
# ---------------------------------------------------------------------------
_GLOW_BLOOM_PAD = 8  # px around logo glow layers (tighter = quieter halo)
_GLOW_TEXT_PAD = 14  # room for stroke + blur (between invisible and muddy box)


def _approx_blur_pixmap(pm, strength=3):
    """Soft blur via downscale then upscale (no Qt GraphicsBlur needed).

    FastTransformation keeps a cold team-name halo from holding the GIL
    long enough to skip several scroll refreshes.
    """
    if pm is None or pm.isNull() or strength <= 1:
        return pm
    w, h = pm.width(), pm.height()
    sw = max(1, w // strength)
    sh = max(1, h // strength)
    small = pm.scaled(
        sw, sh, QtCore.Qt.IgnoreAspectRatio, QtCore.Qt.FastTransformation
    )
    return small.scaled(
        w, h, QtCore.Qt.IgnoreAspectRatio, QtCore.Qt.FastTransformation
    )


_GLOW_LAYER_CACHE = {}
_LOGO_GLOW_CACHE = {}
_ICON_GLOW_CACHE = {}


def _glow_cache_get(cache, key):
    with _IMAGE_CACHE_LOCK:
        cached = cache.get(key)
        if cached is None:
            return None
        # Insertion order is recency. A hit must not drop the entry.
        del cache[key]
        cache[key] = cached
        return cached


def _glow_cache_put(cache, key, value, limit):
    with _IMAGE_CACHE_LOCK:
        if key in cache:
            del cache[key]
        cache[key] = value
        # Drop the oldest entry only. Clearing the whole cache forced every
        # later card (and the next QB rotation) to rebuild every halo.
        while len(cache) > limit:
            cache.pop(next(iter(cache)))


def _text_glow_layers(font, text, glow_color):
    """Bloom images for this text. Team names repeat every refresh, so cache them.

    Anchor with pad + ascent (same baseline model as drawText). Keep stroke
    and blur modest so post-game headers / team names get a tight halo, not
    a muddy box behind the glyphs.
    """
    gc = QtGui.QColor(glow_color)
    key = (
        "v5",  # slightly stronger than v4 mid glow
        text,
        font.family(),
        int(font.pixelSize()),
        int(font.weight()),
        bool(font.bold()),
        gc.rgba(),
    )
    cached = _glow_cache_get(_GLOW_LAYER_CACHE, key)
    if cached is not None:
        return cached

    fm = QtGui.QFontMetrics(font)
    pad = _GLOW_TEXT_PAD
    ascent = max(1, int(fm.ascent()))
    descent = max(0, int(fm.descent()))
    text_w = max(1, int(fm.horizontalAdvance(text)))
    tw = max(1, text_w + pad * 2)
    th = max(1, ascent + descent + pad * 2)
    ox = float(pad)
    oy = float(pad + ascent)

    glow = _blank_image(tw, th)
    gp = QtGui.QPainter(glow)
    gp.setRenderHint(QtGui.QPainter.TextAntialiasing, True)
    gp.setRenderHint(QtGui.QPainter.Antialiasing, True)
    path = QtGui.QPainterPath()
    path.addText(ox, oy, font, text)
    for width, alpha in ((6, 80), (4, 120)):
        pen = QtGui.QPen(QtGui.QColor(gc.red(), gc.green(), gc.blue(), alpha))
        pen.setWidth(width)
        pen.setJoinStyle(QtCore.Qt.RoundJoin)
        pen.setCapStyle(QtCore.Qt.RoundCap)
        gp.strokePath(path, pen)
    core = QtGui.QColor(gc.red(), gc.green(), gc.blue(), 165)
    gp.fillPath(path, core)
    gp.end()

    bloom = _approx_blur_pixmap(glow, strength=5)
    time.sleep(0)
    bloom = _approx_blur_pixmap(bloom, strength=3)
    time.sleep(0)
    wide = _approx_blur_pixmap(bloom, strength=5)
    layers = (bloom, wide, ox, oy)
    _glow_cache_put(_GLOW_LAYER_CACHE, key, layers, 1600)
    time.sleep(0)
    return layers


def _draw_text_glow(painter, x, y, text, fill_color, glow_color):
    """Soft diffuse halo *behind* text, then crisp fill on top (no bold edge)."""
    if not text or not str(text).strip():
        painter.setPen(QtGui.QColor(fill_color))
        painter.drawText(x, y, text)
        return
    bloom, wide, ox, oy = _text_glow_layers(painter.font(), text, glow_color)
    # ox/oy are baseline offsets inside the bloom image (pad, pad+ascent).
    bx = int(round(x - ox))
    by = int(round(y - oy))
    painter.setOpacity(0.28)
    painter.drawImage(bx, by, wide)
    painter.setOpacity(0.42)
    painter.drawImage(bx, by, bloom)
    painter.setOpacity(1.0)

    # Crisp original on top — unchanged size/weight (no near-offset fill copies)
    painter.setPen(QtGui.QColor(fill_color))
    painter.drawText(x, y, text)


def _make_white_silhouette(pixmap):
    if pixmap is None or pixmap.isNull():
        return None
    sil = _blank_image(pixmap.width(), pixmap.height())
    sp = QtGui.QPainter(sil)
    sp.drawImage(0, 0, pixmap)
    sp.setCompositionMode(QtGui.QPainter.CompositionMode_SourceIn)
    sp.fillRect(sil.rect(), QtGui.QColor(255, 255, 255, 255))
    sp.end()
    return sil


def _logo_glow_layers(pixmap):
    """Faint white bloom for this logo. Logos repeat on every card rebuild."""
    key = (int(pixmap.cacheKey()), pixmap.width(), pixmap.height())
    cached = _glow_cache_get(_LOGO_GLOW_CACHE, key)
    if cached is not None:
        return cached
    sil = _make_white_silhouette(pixmap)
    if sil is None:
        return None
    w, h = pixmap.width(), pixmap.height()
    pad = _GLOW_BLOOM_PAD
    big_w = int(w * 1.22) + pad * 2
    big_h = int(h * 1.22) + pad * 2
    layer = _blank_image(big_w, big_h)
    lp = QtGui.QPainter(layer)
    scaled = sil.scaled(
        int(w * 1.15), int(h * 1.15),
        QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation,
    )
    sx = (big_w - scaled.width()) // 2
    sy = (big_h - scaled.height()) // 2
    lp.drawImage(sx, sy, scaled)
    lp.end()
    bloom = _approx_blur_pixmap(layer, strength=4)
    bloom = _approx_blur_pixmap(bloom, strength=3)
    wider = _approx_blur_pixmap(bloom, strength=2)
    layers = (bloom, wider)
    _glow_cache_put(_LOGO_GLOW_CACHE, key, layers, 80)
    time.sleep(0)
    return layers


def _draw_logo_white_glow(painter, x, y, pixmap):
    """Faint soft white bloom *behind* logo (scaled+blurred silhouette)."""
    if pixmap is None or pixmap.isNull():
        return
    layers = _logo_glow_layers(pixmap)
    if not layers:
        painter.drawImage(x, y, pixmap)
        return
    bloom, wider = layers
    w, h = pixmap.width(), pixmap.height()
    painter.setOpacity(0.18)
    painter.drawImage(
        x + (w - bloom.width()) // 2,
        y + (h - bloom.height()) // 2,
        bloom,
    )
    painter.setOpacity(0.09)
    painter.drawImage(
        x + (w - wider.width()) // 2,
        y + (h - wider.height()) // 2,
        wider,
    )
    painter.setOpacity(1.0)
    painter.drawImage(x, y, pixmap)


def _timeout_mark_row(score_x, score_w, mark_w, gap):
    """Left edge and width of the three timeout dashes, centered on the score column."""
    mark_w = max(4, int(mark_w))
    gap = int(gap)
    row_w = 3 * mark_w + 2 * gap
    x0 = int(score_x + (score_w - row_w) / 2)
    return x0, row_w, mark_w


def _draw_timeout_bars(painter, score_x, score_w, y, remaining, bar_h, gap, mark_w,
                       color=None):
    """One row of three timeout dashes under a score. Filled = left, blank = used.

    Slots stay put: a used timeout leaves an empty outline instead of
    closing the gap. Filled marks match the team-name color.
    """
    if remaining is None:
        return
    try:
        left = int(remaining)
    except (TypeError, ValueError):
        return
    left = max(0, min(3, left))
    x0, _row_w, mark_w = _timeout_mark_row(score_x, score_w, mark_w, gap)
    yy = int(y)
    fill = QtGui.QColor(color) if color is not None else QtGui.QColor("#FFFFFF")
    used = QtGui.QColor(fill)
    used.setAlpha(80)
    for i in range(3):
        xx = int(x0 + i * (mark_w + gap))
        if i < left:
            painter.fillRect(xx, yy, mark_w, bar_h, fill)
        else:
            # Same box as a filled dash. A stroked rect sits off that plane.
            painter.fillRect(xx, yy, mark_w, 1, used)
            if bar_h > 1:
                painter.fillRect(xx, yy + bar_h - 1, mark_w, 1, used)
            if bar_h > 2:
                painter.fillRect(xx, yy, 1, bar_h, used)
                painter.fillRect(xx + mark_w - 1, yy, 1, bar_h, used)


def _icon_glow_layers(pixmap):
    key = (int(pixmap.cacheKey()), pixmap.width(), pixmap.height())
    cached = _glow_cache_get(_ICON_GLOW_CACHE, key)
    if cached is not None:
        return cached
    sil = _make_white_silhouette(pixmap)
    if sil is None:
        return None
    w, h = pixmap.width(), pixmap.height()
    bw = max(1, int(w * 1.28))
    bh = max(1, int(h * 1.28))
    big = sil.scaled(
        bw, bh, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation,
    )
    bloom = _approx_blur_pixmap(big, strength=3)
    _glow_cache_put(_ICON_GLOW_CACHE, key, bloom, 32)
    time.sleep(0)
    return bloom


def _draw_icon_glow(painter, x, y, pixmap):
    """Soft white bloom behind small icons (possession football)."""
    if pixmap is None or pixmap.isNull():
        return
    bloom = _icon_glow_layers(pixmap)
    if bloom is None:
        painter.drawImage(x, y, pixmap)
        return
    w, h = pixmap.width(), pixmap.height()
    painter.setOpacity(0.16)
    painter.drawImage(
        x + (w - bloom.width()) // 2,
        y + (h - bloom.height()) // 2,
        bloom,
    )
    painter.setOpacity(1.0)
    painter.drawImage(x, y, pixmap)


def _game_visual_key(game, qb_rotate_index, settings):
    """Tuple of fields that affect card pixels (for skip-rebuild fingerprint)."""
    show_qb = settings.get("show_qb_stats", True)
    show_lp = settings.get("show_last_play", True)
    show_drive = settings.get("show_drive_summary", False)
    state = game.get("state")
    # Break cards paint the linescore heading, not down / play / football.
    # Fingerprint only what is drawn so a stale dd/poss flip cannot reinstall.
    heading = _break_heading(game) if state in ("in", "post") else ""
    live_sit = state == "in" and not heading
    return (
        game.get("game_id"),
        state,
        game.get("away_id"),
        game.get("home_id"),
        game.get("away_name"),
        game.get("home_name"),
        game.get("away_score"),
        game.get("home_score"),
        tuple(game.get("away_lines") or ()),
        tuple(game.get("home_lines") or ()),
        (game.get("down_distance") or "") if live_sit else "",
        (game.get("ball_on") or "") if live_sit else "",
        # Only fingerprint rows that are actually painted; summary-only fields
        # blanked by a scoreboard-first partial must not force a reinstall.
        (game.get("last_play") or "") if (show_lp and live_sit) else "",
        (game.get("drive_summary") or "") if (show_drive and live_sit) else "",
        game.get("status_detail"),
        heading,
        game.get("kickoff"),
        game.get("kickoff_day"),
        _pregame_kickoff_label(game, qb_rotate_index)
        if state == "pre" else "",
        game.get("broadcast"),
        game.get("spread"),
        game.get("total"),
        _pregame_odds_label(game, qb_rotate_index)
        if state == "pre" else "",
        game.get("away_record"),
        game.get("home_record"),
        _possession_display_id(game) if live_sit else "",
        bool(game.get("is_red_zone")) if live_sit else False,
        bool(game.get("is_fourth_down")) if live_sit else False,
        game.get("away_timeouts"),
        game.get("home_timeouts"),
        bool(show_lp),
        bool(show_drive),
        _pick_qb_line(game.get("away_qbs") or [], qb_rotate_index) if show_qb else "",
        _pick_qb_line(game.get("home_qbs") or [], qb_rotate_index) if show_qb else "",
    )


def _game_base_key(game, qb_rotate_index, settings):
    """Pixels that do not change when the clock, down, play, score, or passer line ticks.

    Live updates and passer rotation stamp this image instead of repainting
    logos and names. qb_rotate_index is unused; the passer line is overlay.
    """
    state = game.get("state")
    heading = _break_heading(game) if state in ("in", "post") else ""
    return (
        game.get("game_id"),
        state,
        game.get("away_id"),
        game.get("home_id"),
        game.get("away_name"),
        game.get("home_name"),
        game.get("away_abbr"),
        game.get("home_abbr"),
        tuple(game.get("away_lines") or ()),
        tuple(game.get("home_lines") or ()),
        heading,
        game.get("kickoff"),
        game.get("kickoff_day"),
        _pregame_kickoff_label(game, qb_rotate_index)
        if game.get("state") == "pre" else "",
        game.get("broadcast"),
        game.get("spread"),
        game.get("total"),
        _pregame_odds_label(game, qb_rotate_index)
        if game.get("state") == "pre" else "",
        game.get("away_record"),
        game.get("home_record"),
        # Red-zone side widens that team's record/name gap in the base image.
        (_red_zone_chrome(game) or {}).get("side") or "",
        # Score column is always the 3-digit sample, so 9 → 10 → 100 does not
        # change this image. The digits themselves are the overlay.
        bool(settings.get("show_possession", True)),
    )


def _postgame_visual_key(game, side):
    stats = game.get(f"{side}_post") or {}
    team = game.get("away_name") if side == "away" else game.get("home_name")
    return (
        "post",
        game.get("game_id"),
        side,
        tuple(tuple(s) for s in (stats.get("sections") or ())),
        team,
    )


def _leaders_card_payload(scope, category, rows, week=None, season_year=None):
    """Build a crawl card dict for weekly/season PASS/RUSH/REC leaders."""
    label = _LEADER_CAT_LABEL.get(category, category.upper())
    if scope == "weekly":
        week_txt = f"WEEK {week} " if week else "WEEKLY "
        title = f"{week_txt}{label} LEADERS"
    else:
        year_txt = f"{season_year} " if season_year else ""
        title = f"{year_txt}SEASON {label} LEADERS"
    sections = []
    for row in rows or []:
        rank = row.get("rank") or ""
        name = row.get("name") or "?"
        abbr = row.get("team_abbr") or ""
        line = row.get("line") or ""
        who = f"{name} {abbr}".strip() if abbr else name
        body = f"{who}, {line}" if line else who
        sections.append((f"{rank}.", body))
    accent = ""
    if rows:
        accent = rows[0].get("team_full") or ""
    return {
        "scope": scope,
        "category": category,
        "title": title,
        "sections": sections,
        "accent_team_full": accent,
        "fingerprint": tuple(
            (
                row.get("rank"),
                row.get("athlete_id") or row.get("name"),
                row.get("line"),
                row.get("team_abbr"),
            )
            for row in (rows or [])
        ),
    }


def _leaders_visual_key(card):
    return (
        "leaders",
        card.get("scope"),
        card.get("category"),
        card.get("title"),
        card.get("fingerprint"),
    )


def _standings_visual_key(card):
    return (
        "standings",
        card.get("title"),
        card.get("fingerprint"),
    )


def _strip_card_jobs(
    games,
    qb_rotate_index,
    settings,
    league_leaders=None,
    standings=None,
    next_kickoff=None,
):
    """Scroll order: games (+ post), leaders, idle standings, next-kickoff filler."""
    jobs = []
    want_post = bool(settings.get("include_postgame_stats", False))
    for g in games or []:
        jobs.append((_game_visual_key(g, qb_rotate_index, settings), "game", g, None))
        if not want_post or g.get("state") != "post":
            continue
        for side in ("away", "home"):
            stats = g.get(f"{side}_post") or {}
            if not (stats.get("sections") or []):
                continue
            jobs.append((_postgame_visual_key(g, side), "post", g, side))

    leaders = league_leaders or {}
    has_live = any((g.get("state") == "in") for g in (games or []))
    week = leaders.get("week")
    year = leaders.get("season_year")
    for scope, prefix in (("weekly", "weekly_leaders"), ("season", "season_leaders")):
        mode = settings.get(f"{prefix}_mode", _LEADER_SHOW_OFF)
        if not _leader_show_allowed(mode, has_live):
            continue
        top_n = max(1, min(5, int(settings.get(f"{prefix}_top_n", 3) or 3)))
        bucket = leaders.get(scope) or {}
        for cat in _LEADER_CATS:
            if not settings.get(f"{prefix}_{cat}", True):
                continue
            rows = list(bucket.get(cat) or [])[:top_n]
            if not rows:
                continue
            card = _leaders_card_payload(scope, cat, rows, week=week, season_year=year)
            jobs.append((_leaders_visual_key(card), "leaders", card, None))

    for card in _build_standings_cards(settings, standings, has_live):
        jobs.append((_standings_visual_key(card), "standings", card, None))

    has_game = any(kind == "game" for _k, kind, _g, _s in jobs)
    if not has_game and next_kickoff:
        nk = _next_kickoff_card(next_kickoff, qb_rotate_index)
        if nk:
            jobs.append((_standings_visual_key(nk), "standings", nk, None))
    return jobs


def _paint_crawl_card(host, sections, accent_team_full=""):
    """Shared one-line header/body crawl used by post-game and league leaders."""
    settings = host.settings
    h = host.ticker_height
    dpr = host.dpr
    team_color = QtGui.QColor(get_team_color(accent_team_full or "", settings))
    if not accent_team_full:
        team_color = QtGui.QColor("#FFD700")
    glow_names = bool(settings.get("glow_team_names", False))
    glow_all = bool(settings.get("glow_all", False))

    font = QtGui.QFont(
        getattr(host, "postgame_font", None)
        or getattr(host, "situation_font", None)
        or getattr(host, "small_font_bold", host.small_font)
    )
    fm = QtGui.QFontMetrics(font)
    body_color = QtGui.QColor("#FFFFFF")
    gap = "  "
    runs = []
    for i, section in enumerate(sections or []):
        if not section or len(section) < 2:
            continue
        header, body = section[0], section[1]
        if i:
            runs.append((gap, body_color, glow_all))
        if header:
            runs.append((f"{header}:", team_color, glow_names or glow_all))
        if body:
            runs.append((f" {body}", body_color, glow_all))

    line_w = sum(fm.horizontalAdvance(text) for text, _c, _g in runs if text)
    pad = 10
    total_w = max(48, pad + line_w + pad)
    image = QtGui.QImage(
        max(1, int(total_w * dpr)),
        max(1, int(h * dpr)),
        QtGui.QImage.Format_ARGB32_Premultiplied,
    )
    image.setDevicePixelRatio(dpr)
    image.fill(0)
    painter = QtGui.QPainter(image)
    painter.setRenderHint(QtGui.QPainter.TextAntialiasing, True)
    painter.setFont(font)
    cap = fm.capHeight()
    if cap <= 0:
        cap = -fm.tightBoundingRect("ABCDEFGHIJKLMNOPQRSTUVWXYZ").top()
    if cap <= 0:
        cap = fm.ascent()
    y = int(round(h / 2.0 + cap / 2.0))
    x = float(pad)
    for text, color, do_glow in runs:
        if not text:
            continue
        ix = int(round(x))
        if do_glow:
            _draw_text_glow(painter, ix, y, text, color, color)
        else:
            painter.setPen(color)
            painter.drawText(ix, y, text)
        x += fm.horizontalAdvance(text)
    painter.end()
    time.sleep(0)
    return image


def build_postgame_stats_card(host, game, side):
    """One-line crawl: TEAM PASS / RUSH / REC / SACKS / TACKLE; headers in team color."""
    stats = game.get(f"{side}_post") or {}
    sections = stats.get("sections") or []
    team_full = (
        stats.get("team_full")
        or (game.get("away_name") if side == "away" else game.get("home_name"))
        or ""
    )
    return _paint_crawl_card(host, sections, accent_team_full=team_full)


def build_league_leaders_card(host, card):
    """One-line crawl: WEEKLY/SEASON PASSING|RUSHING|RECEIVING LEADERS."""
    title = card.get("title") or "LEADERS"
    bits = []
    for section in card.get("sections") or []:
        if not section or len(section) < 2:
            continue
        header, body = section[0], section[1]
        bit = f"{header} {body}".strip() if header else (body or "").strip()
        if bit:
            bits.append(bit)
    return _paint_crawl_card(
        host,
        [(title, "  ".join(bits))],
        accent_team_full=card.get("accent_team_full") or "",
    )


def build_standings_card(host, card):
    """One-line crawl: division standings or next-kickoff filler."""
    title = card.get("title") or "STANDINGS"
    bits = []
    for section in card.get("sections") or []:
        if not section or len(section) < 2:
            continue
        header, body = section[0], section[1]
        bit = f"{header} {body}".strip() if header else (body or "").strip()
        if bit:
            bits.append(bit)
    return _paint_crawl_card(
        host,
        [(title, "  ".join(bits))],
        accent_team_full=card.get("accent_team_full") or "",
    )


def _host_settings(host):
    """Settings for strip/layout, including session-only overrides on the ticker."""
    if host is None:
        return get_settings()
    fn = getattr(host, "_effective_settings", None)
    if callable(fn):
        return fn()
    return getattr(host, "settings", None) or get_settings()


def _host_strip_jobs(host, games=None, qb_rotate_index=None):
    """Build strip jobs using host-held standings / next-kickoff extras."""
    return _strip_card_jobs(
        games if games is not None else (getattr(host, "games", None) or []),
        host.qb_rotate_index if qb_rotate_index is None else qb_rotate_index,
        _host_settings(host),
        league_leaders=getattr(host, "_league_leaders", None),
        standings=getattr(host, "_standings", None),
        next_kickoff=getattr(host, "_next_kickoff", None),
    )


def build_game_card(host, game, qb_rotate_index=0, layer="full", target=None):
    """Render one game to a QImage (logical coords, DPR-scaled).

    layer "full" paints everything. "base" skips the live overlay (scores,
    timeouts, possession, clock / down / play) so that image can be cached.
    "overlay" paints only that overlay onto target (a copy of the base).
    """
    settings = host.settings
    h = host.ticker_height
    dpr = host.dpr

    away_full = game["away_name"]
    home_full = game["home_name"]
    away_label = display_team_name(away_full, settings).upper()
    home_label = display_team_name(home_full, settings).upper()
    away_color = QtGui.QColor(get_team_color(away_full, settings))
    home_color = QtGui.QColor(get_team_color(home_full, settings))

    logo_size = max(40, int(h * 1.10))  # 2× prior (was h * 0.55)
    away_logo = get_team_logo(away_full, logo_size)
    home_logo = get_team_logo(home_full, logo_size)
    away_lpad, away_rpad, away_tpad, _away_bpad, away_vis_w, away_vis_h = _logo_visual(
        away_logo, (away_full, logo_size),
    )
    home_lpad, home_rpad, home_tpad, _home_bpad, home_vis_w, home_vis_h = _logo_visual(
        home_logo, (home_full, logo_size),
    )

    metrics = QtGui.QFontMetrics(host.main_font)
    score_font = getattr(host, "score_font", host.main_font)
    score_m = QtGui.QFontMetrics(score_font)
    small_m = QtGui.QFontMetrics(host.small_font)
    tiny_m = QtGui.QFontMetrics(host.tiny_font)
    time_m = QtGui.QFontMetrics(host.time_font)

    show_qb = settings.get("show_qb_stats", True)
    show_lp = settings.get("show_last_play", True)
    show_drive = settings.get("show_drive_summary", False)
    show_ball = settings.get("show_ball_on", True)
    show_poss = settings.get("show_possession", True)
    glow_names = bool(settings.get("glow_team_names", False))
    glow_all = bool(settings.get("glow_all", False))

    away_qb_list = game.get("away_qbs") or []
    home_qb_list = game.get("home_qbs") or []
    away_qb_segs = _pick_qb_segments(away_qb_list, qb_rotate_index) if show_qb else []
    home_qb_segs = _pick_qb_segments(home_qb_list, qb_rotate_index) if show_qb else []
    away_qb = "".join(t for t, _ in away_qb_segs)
    home_qb = "".join(t for t, _ in home_qb_segs)

    away_name_w = metrics.horizontalAdvance(away_label)
    home_name_w = metrics.horizontalAdvance(home_label)
    bold_small = getattr(host, "small_font_bold", host.small_font)  # Gotham Black full size
    regular_small = getattr(host, "small_font_regular", host.small_font)  # same face, size-1
    qb_faux = bool(getattr(host, "qb_faux_bold", False))
    away_qb_w = _qb_segments_width(away_qb_segs, bold_small, regular_small, qb_faux) if away_qb_segs else 0
    home_qb_w = _qb_segments_width(home_qb_segs, bold_small, regular_small, qb_faux) if home_qb_segs else 0
    # Reserve the widest passer line so a rotation does not change card width
    # or force a new base image.
    away_qb_slot = away_qb_w
    home_qb_slot = home_qb_w
    if show_qb:
        for _qi in range(max(len(away_qb_list), len(home_qb_list))):
            if _qi < len(away_qb_list):
                away_qb_slot = max(
                    away_qb_slot,
                    _qb_segments_width(
                        _pick_qb_segments(away_qb_list, _qi),
                        bold_small, regular_small, qb_faux,
                    ),
                )
            if _qi < len(home_qb_list):
                home_qb_slot = max(
                    home_qb_slot,
                    _qb_segments_width(
                        _pick_qb_segments(home_qb_list, _qi),
                        bold_small, regular_small, qb_faux,
                    ),
                )

    state = game.get("state")
    # Records sit outside the names (away left of name, home right) for every
    # state. ESPN scoreboard updates W-L when a game goes final; visual keys
    # include the record strings so cards rebuild after that change.
    away_rec = (game.get("away_record") or "").strip()
    home_rec = (game.get("home_record") or "").strip()
    # Territory comes from the stored spot, even when the spot is hidden.
    # Only the offensive team in the red zone gets a wider record|name slot.
    rz_chrome = _red_zone_chrome(game)
    rz_side = (rz_chrome or {}).get("side") or ""
    _rec_space = tiny_m.horizontalAdvance(" ")
    away_rec_gap = _rz_record_name_gap(bool(away_rec), rz_side == "away", _rec_space)
    home_rec_gap = _rz_record_name_gap(bool(home_rec), rz_side == "home", _rec_space)
    away_rec_w = tiny_m.horizontalAdvance(away_rec) if away_rec else 0
    home_rec_w = tiny_m.horizontalAdvance(home_rec) if home_rec else 0
    away_name_total = away_name_w + away_rec_gap + away_rec_w
    home_name_total = home_name_w + home_rec_gap + home_rec_w
    away_block = max(away_name_total, away_qb_slot)
    home_block = max(home_name_total, home_qb_slot)
    sym = max(away_block, home_block)
    away_block = home_block = sym

    status_detail = (game.get("status_detail") or "").strip()
    # Center linescore for in-game quarter breaks and finals (periods only).
    break_heading = _break_heading(game) if state in ("in", "post") else ""
    linescore = None
    if break_heading:
        linescore = _prepare_linescore(
            getattr(host, "linescore_font", None)
            or getattr(host, "main_font", host.small_font),
            game,
            h,
            heading=break_heading,
            heading_font=host.time_font,
        )
    show_scores = state in ("in", "post")
    away_score = str(game.get("away_score") or "0") if show_scores else ""
    home_score = str(game.get("home_score") or "0") if show_scores else ""
    away_score_w = score_m.horizontalAdvance(away_score) if away_score else 0
    home_score_w = score_m.horizontalAdvance(home_score) if home_score else 0
    # Always the 3-digit sample. 1-, 2-, and 3-digit scores share one column
    # so the center and logos do not shift when the score gains a digit.
    # Digits stay centered in that column: spare width splits toward the logo
    # and toward the center instead of opening one side only.
    _score_slot = score_m.horizontalAdvance("999") if show_scores else 0
    away_score_col = _score_slot if show_scores else 0
    home_score_col = _score_slot if show_scores else 0

    down = (game.get("down_distance") or "").strip()
    ball_on = (game.get("ball_on") or "").strip() if show_ball else ""
    last_play_raw = (game.get("last_play") or "").strip()
    drive_raw = (game.get("drive_summary") or "").strip()
    if show_drive:
        bottom_row = drive_raw or last_play_raw
    elif show_lp:
        bottom_row = last_play_raw
    else:
        bottom_row = ""

    # Pregame / final keep the short center. Live games stack clock, down, play.
    vs_m = QtGui.QFontMetrics(host.vs_font)
    sit_font = sit_m = play_font = play_m = None
    pre_sub_font = pre_sub_m = None
    center_gap = 1
    center_items = []
    center_kind = "main"
    center_main = ""
    center_subs = []
    live_max_play_lines = 2
    if state == "pre":
        center_main = (
            _pregame_kickoff_label(game, qb_rotate_index)
            or status_detail
            or "vs"
        )
        center_kind = "time"
        # Network / spread: clearly larger than small_font, under kickoff size.
        pre_sub_font = QtGui.QFont(host.time_font)
        _time_px = host.time_font.pixelSize()
        if _time_px < 1:
            _time_px = max(6, int(h * 0.16)) + 1
        pre_sub_font.setPixelSize(max(8, _time_px - 2))
        pre_sub_m = QtGui.QFontMetrics(pre_sub_font)
        # Ideal row gap; shrink later if the stack will not fit the bar.
        center_gap = 5
        net = (game.get("broadcast") or "").strip()
        odds = _pregame_odds_label(game, qb_rotate_index)
        if net:
            center_subs.append(net)
        if odds:
            center_subs.append(odds)
        if not center_subs:
            center_subs.append("vs")
    elif linescore:
        center_main_w = linescore["width"]
    elif state == "post":
        # Final with no ESPN linescores: narrow gap between scores only.
        center_main_w = max(12, int(h * 0.18))
        center_items = []
    else:
        # LED Ozone face has no readable lowercase ( "1st" draws as "1SC" ).
        clock_text = status_detail.upper()
        situation_line = _live_situation_line(down, ball_on).upper()
        if rz_chrome and situation_line:
            situation_line = f"{rz_chrome['prefix']}  {situation_line}"
        play_text = bottom_row.upper()
        # Down line: same Ozone LED face as team names / scores / quarter table.
        sit_font = QtGui.QFont(host.situation_font)
        play_font = QtGui.QFont(host.play_font)
        sit_px = sit_font.pixelSize()
        play_px = play_font.pixelSize()
        if sit_px < 1:
            sit_px = max(10, int(h * 0.20))
        if play_px < 1:
            play_px = max(8, min(14, int(h * 0.14)))
        sit_px0, play_px0 = sit_px, play_px
        # Column width and face size come from fixed samples (clock, a long
        # down, a long timeout, the goal-line line on two rows). The live
        # string is wrapped inside that column; it must not change the width.
        max_play_lines = 3
        center_main_w = 48
        while True:
            sit_font.setPixelSize(sit_px)
            play_font.setPixelSize(play_px)
            sit_m = QtGui.QFontMetrics(sit_font)
            play_m = QtGui.QFontMetrics(play_font)
            center_main_w = _stable_live_center_width(time_m, sit_m, play_m)
            plan = _live_center_rows(
                h, time_m, sit_m, play_m, "12:00 - 2ND", "",
                ["LAST PLAY"] * max_play_lines,
                max_play_lines=max_play_lines,
                sit_lines=["GOAL LINE  1ST & GOAL", "ON WSH 49"],
            )
            if plan["reserved"] <= h:
                break
            shrunk = False
            if play_px > 7:
                play_px -= 1
                shrunk = True
            if sit_px > max(8, play_px + 1):
                sit_px -= 1
                shrunk = True
            if not shrunk:
                if max_play_lines > 2:
                    # Shrink play glyphs before giving up a wrap line.
                    max_play_lines = 2
                    sit_px, play_px = sit_px0, play_px0
                    continue
                break
        live_max_play_lines = max_play_lines
        sit_lines = (
            _fit_lines(situation_line, sit_m, center_main_w, 2)
            if situation_line else []
        )
        lp_lines = (
            _fit_lines(play_text, play_m, center_main_w, max_play_lines)
            if play_text else []
        )
        center_gap = 1
        if clock_text:
            center_items.append(("time", clock_text))
        for ln in sit_lines:
            center_items.append(("sit", ln))
        for ln in lp_lines:
            center_items.append(("play", ln))

    if state == "pre":
        _center_fm = time_m if center_kind == "time" else vs_m
        center_main_w = 40
        for label in _pregame_kickoff_candidates(game) or (
            [center_main] if center_main else []
        ):
            center_main_w = max(center_main_w, _center_fm.horizontalAdvance(label))
        for label in _pregame_odds_candidates(game):
            center_main_w = max(center_main_w, pre_sub_m.horizontalAdvance(label))
        for sub in center_subs:
            center_main_w = max(center_main_w, pre_sub_m.horizontalAdvance(sub))
        center_main_w = max(center_main_w, 48)
        if center_main:
            center_items.append((center_kind, center_main))
        for sub in center_subs:
            center_items.append(("sub", sub))
        # Fit kickoff / network / spread in the bar with clear gaps + edge room.
        _pre_heights = []
        if center_main:
            _pre_heights.append(_glyph_line(time_m, center_main)[0])
        for sub in center_subs:
            _pre_heights.append(_glyph_line(pre_sub_m, sub)[0])
        _n_pre = len(_pre_heights)
        if _n_pre > 1:
            _edge = 2
            _content = sum(_pre_heights)
            _avail = h - 2 * _edge
            _need = _content + center_gap * (_n_pre - 1)
            if _need > _avail:
                center_gap = max(2, (_avail - _content) // (_n_pre - 1))
    elif state != "in" and state != "post" and not linescore:
        _center_fm = time_m if center_kind == "time" else vs_m
        center_main_w = max(
            _center_fm.horizontalAdvance(center_main) if center_main else 0,
            40,
        )
        center_main_w = max(center_main_w, 48)
        if center_main:
            center_items.append((center_kind, center_main))

    pad = 8
    # Name ↔ logo stays the ink-to-ink gap. Logo ↔ score column is tighter
    # (logos have uneven canvas pad). Possession no longer sits in that gap.
    gap_name_logo = 10
    gap_logo_score = 6
    # Score column edge to center column edge. The center column is already
    # the reserved text width, so this is the only side slack.
    gap_score_center = 12
    poss_icon = None
    away_has_ball = False
    home_has_ball = False
    # Live only. The icon is painted under that team's timeout dashes, so a
    # possession flip does not change card width. Pregame, final, and dead-ball
    # breaks (halftime / end of quarter / two-minute warning) draw none.
    reserve_poss = bool(show_poss and state == "in")
    if reserve_poss:
        poss_icon = get_football_icon(max(12, int(h * 0.26)))
        poss_id = _possession_display_id(game)
        away_has_ball = bool(poss_id) and poss_id == str(game.get("away_id"))
        home_has_ball = bool(poss_id) and poss_id == str(game.get("home_id"))
    # Pregame has no score column; use the same logo gap as live and final.
    gap_logo_center = gap_logo_score

    if show_scores:
        total_w = (
            pad + away_block + gap_name_logo + away_vis_w + gap_logo_score
            + away_score_col + gap_score_center + center_main_w
            + gap_score_center + home_score_col + gap_logo_score
            + home_vis_w + gap_name_logo + home_block + pad
        )
    else:
        total_w = (
            pad + away_block + gap_name_logo + away_vis_w + gap_logo_center
            + center_main_w + gap_logo_center
            + home_vis_w + gap_name_logo + home_block + pad
        )
    # Inter-card gap is applied in _compose_strip_image (fixed, MLB-like),
    # not as trailing pixels on the card — keeps spacing even for pre/live/final.

    phys_w = max(1, int(total_w * dpr))
    phys_h = max(1, int(h * dpr))
    if target is not None:
        image = target
    else:
        image = QtGui.QImage(phys_w, phys_h, QtGui.QImage.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(dpr)
        image.fill(0)
    painter = QtGui.QPainter(image)
    # Logical coords via devicePixelRatio (no painter.scale — avoids double-DPR)
    painter.setRenderHint(QtGui.QPainter.TextAntialiasing, True)

    def _clear_slot(rx, rw):
        """Erase a reserved column before live overlay ink (full bar height).

        Overlay stamps copy the base then redraw scores / center / timeouts.
        Without a hard erase, a longer prior situation (GOAL LINE wrap) leaves
        glyphs under the new string — the every-poll double-text glitch.
        CompositionMode_Source + transparent is more reliable than Clear on
        premultiplied ARGB across Windows GPUs.
        """
        if layer == "base" or rw <= 0:
            return
        painter.save()
        painter.setCompositionMode(QtGui.QPainter.CompositionMode_Source)
        painter.fillRect(QtCore.QRectF(rx, 0, rw, h), QtGui.QColor(0, 0, 0, 0))
        painter.restore()

    paint_static = layer != "overlay"
    paint_live = layer != "base"

    # Vertical layout — name optically centered on *drawn* logo; QB hangs below.
    # KeepAspectRatio logos are often shorter than logo_size (e.g. 79→59): name Y
    # must use actual pixmap height, not the request box (that sat names too low).
    qb_ascent = small_m.ascent()
    has_qb = bool(away_qb or home_qb)
    # Center on the visible mark, not the transparent canvas.
    away_logo_y = int(round((h - away_vis_h) / 2.0 - away_tpad))
    home_logo_y = int(round((h - home_vis_h) / 2.0 - home_tpad))
    row_logo_h = max(away_vis_h, home_vis_h)
    logo_mid = h / 2.0
    cap = metrics.capHeight()
    if cap <= 0:
        cap = -metrics.tightBoundingRect("ABCDEFGHIJKLMNOPQRSTUVWXYZ").top()
    if cap <= 0:
        cap = metrics.ascent()
    # Baseline: ALL-CAPS glyph mid == logo mid, then optical lift vs oversized logos
    name_y = int(round(logo_mid + cap / 2.0)) - max(4, row_logo_h // 8)
    qb_y = name_y + 4 + qb_ascent if has_qb else None
    if not getattr(host, "_logged_card_align", False):
        host._logged_card_align = True
        print(
            f"[CARD] align h={h} box={logo_size} ink={away_vis_h}x{home_vis_h} "
            f"logo_y={away_logo_y}/{home_logo_y} logo_mid={logo_mid:.1f} "
            f"cap={int(cap)} name_y={name_y} name_vis_mid={name_y - cap / 2.0:.1f} "
            f"qb_y={qb_y}",
            flush=True,
        )

    x = pad
    # Away name (right-justified in block); record OUTSIDE left of name.
    # Red-zone bar sits in the gap: record | bar | name.
    away_lamp_gap_x = None
    painter.setFont(host.main_font)
    _nx = x + away_block - away_name_total
    if paint_static and away_rec:
        painter.setFont(host.tiny_font)
        if glow_all:
            _draw_text_glow(painter, _nx, name_y, away_rec, "#BDBDBD", "#FFFFFF")
        else:
            painter.setPen(QtGui.QColor("#BDBDBD"))
            painter.drawText(_nx, name_y, away_rec)
        painter.setFont(host.main_font)
    if away_rec or rz_side == "away":
        if rz_side == "away":
            away_lamp_gap_x = _nx + away_rec_w
        _nx = _nx + away_rec_w + away_rec_gap
    if paint_static and (glow_names or glow_all):
        # Team-color glow when name glow on; faint white under glow_all alone
        _gc = away_color if glow_names else QtGui.QColor(255, 255, 255)
        _draw_text_glow(painter, _nx, name_y, away_label, away_color, _gc)
    elif paint_static:
        painter.setPen(away_color)
        painter.drawText(_nx, name_y, away_label)
    if layer != "base" and qb_y is not None and away_qb_segs:
        _qx = x + away_block - away_qb_w
        _draw_mixed_text(
            painter, _qx, qb_y, away_qb_segs, bold_small, regular_small,
            "#BDBDBD", glow=glow_all, glow_color="#FFFFFF", faux_bold=qb_faux,
        )
    x += away_block + gap_name_logo - _text_right_slack(metrics, away_label, away_name_w)
    away_logo_x = x - away_lpad
    if paint_static and glow_all:
        _draw_logo_white_glow(painter, away_logo_x, away_logo_y, away_logo)
    elif paint_static:
        painter.drawImage(away_logo_x, away_logo_y, away_logo)
    x += away_vis_w + (gap_logo_score if show_scores else gap_logo_center)

    # Away score (live / final only — blank for pregame).
    # Same optical center as the team name, on the larger score face.
    score_cap = score_m.capHeight()
    if score_cap <= 0:
        score_cap = -score_m.tightBoundingRect("0123456789").top()
    if score_cap <= 0:
        score_cap = score_m.ascent()
    score_y = int(round((name_y - cap / 2.0) + score_cap / 2.0))
    to_bar_h = max(2, int(round(h * 0.04)))
    to_gap = max(4, to_bar_h)
    digit_w = max(8, score_m.horizontalAdvance("0"))
    to_mark_w = max(4, (int(digit_w) - 2 * to_gap) // 3)
    ink = score_m.tightBoundingRect("08")
    timeout_y = score_y + max(1, ink.bottom()) + 3
    if timeout_y + to_bar_h > h - 1:
        timeout_y = max(0, h - 1 - to_bar_h)

    def _paint_timeouts(score_x, score_w, remaining, color):
        if state != "in":
            return
        _draw_timeout_bars(
            painter, score_x, score_w, timeout_y, remaining, to_bar_h, to_gap,
            to_mark_w, color,
        )

    def _paint_poss_under(score_x, score_w, has_ball, side):
        """Football centered on this team's timeout dashes, just beneath them.

        Only the offense is drawn. The icon keeps its normal size unless it
        would cover the dashes, the score, the logo, the name/QB column, or
        the center text (down and distance). Then it nudges down off the
        dashes or scales just enough to clear them.
        """
        if not (
            paint_live and has_ball and poss_icon is not None
            and not poss_icon.isNull()
        ):
            return
        row_x, row_w, _mw = _timeout_mark_row(score_x, score_w, to_mark_w, to_gap)
        icon = poss_icon
        nudge = 1
        ix = iy = 0
        glyph_top = int(score_y - score_cap) - 1
        glyph_h = max(1, int(timeout_y) - glyph_top)
        blockers = [
            QtCore.QRect(int(score_x), glyph_top, int(score_w), glyph_h),
        ]
        if side == "away":
            blockers.append(QtCore.QRect(
                int(away_logo_x + away_lpad),
                int(away_logo_y + away_tpad),
                max(1, int(away_vis_w)),
                max(1, int(away_vis_h)),
            ))
            blockers.append(QtCore.QRect(int(pad), 0, int(away_block), int(h)))
            blockers.append(QtCore.QRect(
                int(score_x + score_w + gap_score_center),
                0,
                max(1, int(center_main_w)),
                int(h),
            ))
        else:
            logo_left = int(score_x + score_w + gap_logo_score)
            blockers.append(QtCore.QRect(
                logo_left,
                int(home_logo_y + home_tpad),
                max(1, int(home_vis_w)),
                max(1, int(home_vis_h)),
            ))
            blockers.append(QtCore.QRect(
                logo_left + int(home_vis_w) + int(gap_name_logo),
                0,
                int(home_block) + int(pad),
                int(h),
            ))
            blockers.append(QtCore.QRect(
                int(center_left), 0, max(1, int(center_w)), int(h),
            ))
        dots = QtCore.QRect(int(row_x), int(timeout_y), int(row_w), int(to_bar_h))
        for _attempt in range(6):
            iy = int(timeout_y + to_bar_h + nudge)
            room = (h - 1) - iy
            if room < 8:
                return
            if icon.height() > room:
                icon = icon.scaled(
                    room, room,
                    QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation,
                )
            ix = int(round(row_x + (row_w - icon.width()) / 2.0))
            rect = QtCore.QRect(ix, iy, max(1, icon.width()), max(1, icon.height()))
            hit = dots if rect.intersects(dots) else None
            if hit is None:
                hit = next((b for b in blockers if rect.intersects(b)), None)
            if hit is None:
                break
            if hit is dots or hit.bottom() <= int(timeout_y + to_bar_h):
                nudge += 2
                continue
            nxt = max(8, icon.width() - 2)
            if nxt >= icon.width():
                break
            icon = icon.scaled(
                nxt, nxt,
                QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation,
            )
        if glow_all:
            _draw_icon_glow(painter, ix, iy, icon)
        else:
            painter.drawImage(ix, iy, icon)

    away_score_x = x
    if show_scores:
        away_score_x = x
        if paint_live:
            _clear_slot(x, away_score_col)
            painter.setFont(score_font)
            score_draw_x = x + max(0, (away_score_col - away_score_w) // 2)
            if glow_all:
                _draw_text_glow(painter, score_draw_x, score_y, away_score, "#FFFFFF", "#FFFFFF")
            else:
                painter.setPen(QtGui.QColor("#FFFFFF"))
                painter.drawText(score_draw_x, score_y, away_score)
            _paint_timeouts(
                away_score_x, away_score_col, game.get("away_timeouts"), away_color,
            )
            _paint_poss_under(
                away_score_x, away_score_col, away_has_ball, "away",
            )
        x += away_score_col + gap_score_center
    else:
        away_score_x = x  # center starts immediately after logo gap

    # Center column — live: clock / down on spot / play, all between the scores.
    center_left = x
    center_w = center_main_w
    # Live clock/down/play is the overlay. Linescore and pregame stay on the base.
    live_center = state == "in" and not linescore
    # Always wipe the full center column before any live situation ink so a
    # 1-line → 2-line GOAL LINE wrap (or a stamp over a prior stamp) cannot
    # leave old red glyphs under the new string.
    if live_center and paint_live:
        _clear_slot(center_left, center_w)
    draw_center = paint_live if live_center else paint_static

    if draw_center and linescore:
        _draw_linescore(
            painter, center_left, center_w, h, linescore, away_color, home_color,
        )
    elif draw_center and center_items:
        live_clock = state == "in" and any(k == "time" for k, _ in center_items)
        live_rows = None
        if live_clock:
            clock_text = next((t for k, t in center_items if k == "time"), "")
            sit_text = next((t for k, t in center_items if k == "sit"), "")
            play_lines = [t for k, t in center_items if k == "play"]
            live_rows = _live_center_rows(
                h, time_m, sit_m, play_m, clock_text, sit_text, play_lines,
                max_play_lines=live_max_play_lines,
                sit_lines=[t for k, t in center_items if k == "sit"],
            )
        else:
            item_metrics = []
            for kind, text in center_items:
                if kind == "main":
                    fm = vs_m
                elif kind == "sub":
                    fm = pre_sub_m if pre_sub_m is not None else small_m
                elif kind == "time":
                    fm = time_m
                else:
                    fm = small_m
                item_metrics.append(_glyph_line(fm, text))
            stack_h = (
                sum(hgt for hgt, _ in item_metrics)
                + center_gap * (len(item_metrics) - 1)
            )
            cy = (h - stack_h) // 2
        clock_blue = live_clock and _clock_over_two_minutes(
            next((t for k, t in center_items if k == "time"), "")
        )
        play_i = 0
        sit_i = 0
        for i, (kind, text) in enumerate(center_items):
            if kind == "time":
                painter.setFont(host.time_font)
                fm = time_m
                if _clock_under_two_minutes(text):
                    fill = "#FFD700"
                elif clock_blue:
                    fill = "#00BFFF"
                else:
                    fill = "#FFFFFF"
            elif kind == "main":
                painter.setFont(host.vs_font)
                fm = vs_m
                fill = "#FFD700" if state == "post" else "#FFFFFF"
            elif kind == "sub":
                if pre_sub_font is not None:
                    painter.setFont(pre_sub_font)
                    fm = pre_sub_m
                else:
                    painter.setFont(host.small_font)
                    fm = small_m
                fill = "#A0A0A0"
            elif kind == "sit":
                painter.setFont(sit_font)
                fm = sit_m
                fill = _sit_word_color(game, clock_blue, settings)
            else:
                painter.setFont(play_font)
                fm = play_m
                fill = "#D0D0D0"
            if live_rows is not None:
                if kind == "time":
                    top, vis_ascent = live_rows["time"]
                elif kind == "sit":
                    _sit_slots = ("sit", "sit2")
                    slot = _sit_slots[min(sit_i, len(_sit_slots) - 1)]
                    sit_i += 1
                    top, vis_ascent = live_rows[slot]
                else:
                    _play_slots = ("play", "play2", "play3")
                    slot = _play_slots[min(play_i, len(_play_slots) - 1)]
                    play_i += 1
                    top, vis_ascent = live_rows[slot]
                ty = top + vis_ascent
            else:
                vis_h, vis_ascent = item_metrics[i]
                ty = cy + vis_ascent
                cy += vis_h + center_gap
            tw = fm.horizontalAdvance(text)
            tx = center_left + (center_w - tw) // 2
            # Pixel Font7 smears under TextAntialiasing; disable for play
            # lines only, then restore whatever the card painter had set.
            _play_aa_prev = None
            if kind == "play":
                _play_aa_prev = painter.testRenderHint(
                    QtGui.QPainter.TextAntialiasing
                )
                painter.setRenderHint(QtGui.QPainter.TextAntialiasing, False)
            if kind == "time" and clock_blue:
                left, dash, right = _split_clock_line(text)
                if dash:
                    if glow_all:
                        _draw_text_glow(painter, tx, ty, left, "#00BFFF", "#00BFFF")
                    else:
                        painter.setPen(QtGui.QColor("#00BFFF"))
                        painter.drawText(tx, ty, left)
                    tx += fm.horizontalAdvance(left)
                    if glow_all:
                        _draw_text_glow(painter, tx, ty, dash, "#FFFFFF", "#FFFFFF")
                    else:
                        painter.setPen(QtGui.QColor("#FFFFFF"))
                        painter.drawText(tx, ty, dash)
                    tx += fm.horizontalAdvance(dash)
                    if right:
                        if glow_all:
                            _draw_text_glow(painter, tx, ty, right, "#00BFFF", "#00BFFF")
                        else:
                            painter.setPen(QtGui.QColor("#00BFFF"))
                            painter.drawText(tx, ty, right)
                elif glow_all:
                    _draw_text_glow(painter, tx, ty, text, fill, "#FFFFFF")
                else:
                    painter.setPen(QtGui.QColor(fill))
                    painter.drawText(tx, ty, text)
            elif kind == "sit":
                # Red zone paints the whole line red, including '&' and 'ON'.
                pieces = (
                    ((text, False),)
                    if rz_chrome
                    else _sit_color_segments(text)
                )
                for piece, is_mark in pieces:
                    color = "#FFFFFF" if is_mark else fill
                    if glow_all:
                        _draw_text_glow(painter, tx, ty, piece, color, "#FFFFFF")
                    else:
                        painter.setPen(QtGui.QColor(color))
                        painter.drawText(tx, ty, piece)
                    tx += fm.horizontalAdvance(piece)
            elif glow_all:
                _draw_text_glow(painter, tx, ty, text, fill, "#FFFFFF")
            else:
                painter.setPen(QtGui.QColor(fill))
                painter.drawText(tx, ty, text)
            if _play_aa_prev is not None:
                painter.setRenderHint(
                    QtGui.QPainter.TextAntialiasing, _play_aa_prev
                )

    x += center_w
    if show_scores:
        x += gap_score_center
        home_score_x = x
        if paint_live:
            _clear_slot(x, home_score_col)
            painter.setFont(score_font)
            score_draw_x = x + max(0, (home_score_col - home_score_w) // 2)
            if glow_all:
                _draw_text_glow(painter, score_draw_x, score_y, home_score, "#FFFFFF", "#FFFFFF")
            else:
                painter.setPen(QtGui.QColor("#FFFFFF"))
                painter.drawText(score_draw_x, score_y, home_score)
            _paint_timeouts(
                home_score_x, home_score_col, game.get("home_timeouts"), home_color,
            )
            _paint_poss_under(
                home_score_x, home_score_col, home_has_ball, "home",
            )
        x += home_score_col + gap_logo_score
    else:
        x += gap_logo_center
        home_score_x = x

    home_logo_x = x - home_lpad
    if paint_static and glow_all:
        _draw_logo_white_glow(painter, home_logo_x, home_logo_y, home_logo)
    elif paint_static:
        painter.drawImage(home_logo_x, home_logo_y, home_logo)
    x += home_vis_w + gap_name_logo - _text_left_slack(metrics, home_label)

    painter.setFont(host.main_font)
    if paint_static and (glow_names or glow_all):
        _gc = home_color if glow_names else QtGui.QColor(255, 255, 255)
        _draw_text_glow(painter, x, name_y, home_label, home_color, _gc)
    elif paint_static:
        painter.setPen(home_color)
        painter.drawText(x, name_y, home_label)
    # Home order is mirrored: name | bar | record.
    home_lamp_gap_x = (x + home_name_w) if rz_side == "home" else None
    if paint_static and home_rec:
        painter.setFont(host.tiny_font)
        rx = x + home_name_w + home_rec_gap
        if glow_all:
            _draw_text_glow(painter, rx, name_y, home_rec, "#BDBDBD", "#FFFFFF")
        else:
            painter.setPen(QtGui.QColor("#BDBDBD"))
            painter.drawText(rx, name_y, home_rec)
    if layer != "base" and qb_y is not None and home_qb_segs:
        _draw_mixed_text(
            painter, x, qb_y, home_qb_segs, bold_small, regular_small,
            "#BDBDBD", glow=glow_all, glow_color="#FFFFFF", faux_bold=qb_faux,
        )

    # Steady lamp only (opponent's 20 through 11), in the record/name gap.
    # Inside the 10 the same rect is stored and pulsed in the GUI paint so a
    # cached pixmap does not freeze one frame of the blink.
    lamp_rect = None
    if rz_side == "away" and away_lamp_gap_x is not None:
        lamp_rect = _rz_lamp_rect(away_lamp_gap_x, away_rec_gap, name_y, cap)
    elif rz_side == "home" and home_lamp_gap_x is not None:
        lamp_rect = _rz_lamp_rect(home_lamp_gap_x, home_rec_gap, name_y, cap)
    if paint_live and lamp_rect and not rz_chrome.get("pulse"):
        _paint_rz_lamp(painter, *lamp_rect)

    painter.end()
    if layer != "base" and lamp_rect and rz_chrome.get("pulse"):
        _remember_rz_lamp(image, lamp_rect)
    return image


def stamp_live_card(base, host, game, qb_rotate_index=0):
    """Copy the cached base and paint only the live overlay onto it."""
    img = base.copy()
    return build_game_card(
        host, game, qb_rotate_index, layer="overlay", target=img,
    )


# ---------------------------------------------------------------------------
# Settings dialog
# ---------------------------------------------------------------------------
def _ticker_ui_font_family():
    """Bundled Ozone (or resolved ticker face) for dialog chrome."""
    try:
        return load_ticker_font() or "Ozone"
    except Exception:
        return "Ozone"


def _ticker_dialog_stylesheet():
    """Dark LED-board QSS matching the ticker bar (Ozone, green phosphor)."""
    fam = _ticker_ui_font_family().replace("\\", "\\\\").replace('"', '\\"')
    return f"""
    QDialog#TickerChromeDialog {{
        background: transparent;
        color: #c8f0c8;
        font-family: "{fam}";
        font-size: 13px;
    }}
    QDialog#TickerChromeDialog QWidget {{
        font-family: "{fam}";
        color: #c8f0c8;
        background: transparent;
    }}
    QDialog#TickerChromeDialog QTabWidget::pane {{
        border: 1px solid #1e3a1e;
        background-color: rgba(8, 14, 8, 210);
        top: -1px;
    }}
    QDialog#TickerChromeDialog QTabBar::tab {{
        background-color: #0a120a;
        color: #6a8a6a;
        padding: 8px 16px;
        border: 1px solid #1e3a1e;
        margin-right: 2px;
        min-width: 72px;
    }}
    QDialog#TickerChromeDialog QTabBar::tab:selected {{
        background-color: #142414;
        color: #b8ffb8;
        border-bottom-color: #142414;
    }}
    QDialog#TickerChromeDialog QTabBar::tab:hover {{
        color: #9ada9a;
    }}
    QDialog#TickerChromeDialog QLabel {{
        color: #c8f0c8;
        background: transparent;
    }}
    QDialog#TickerChromeDialog QGroupBox {{
        color: #9aca9a;
        border: 1px solid #1e3a1e;
        border-radius: 0;
        margin-top: 12px;
        padding-top: 10px;
        background-color: rgba(6, 12, 6, 160);
    }}
    QDialog#TickerChromeDialog QGroupBox::title {{
        subcontrol-origin: margin;
        left: 10px;
        padding: 0 6px;
        color: #b8ffb8;
    }}
    QDialog#TickerChromeDialog QLineEdit,
    QDialog#TickerChromeDialog QSpinBox,
    QDialog#TickerChromeDialog QComboBox,
    QDialog#TickerChromeDialog QListWidget,
    QDialog#TickerChromeDialog QTableWidget,
    QDialog#TickerChromeDialog QTextEdit,
    QDialog#TickerChromeDialog QPlainTextEdit {{
        background-color: #0a120a;
        color: #d0f5d0;
        border: 1px solid #2a4a2a;
        border-radius: 0;
        padding: 3px 6px;
        selection-background-color: #1a4a1a;
        selection-color: #e8ffe8;
    }}
    QDialog#TickerChromeDialog QComboBox::drop-down {{
        border: none;
        width: 20px;
    }}
    QDialog#TickerChromeDialog QComboBox QAbstractItemView {{
        background-color: #0a120a;
        color: #d0f5d0;
        border: 1px solid #2a4a2a;
        selection-background-color: #1a4a1a;
    }}
    QDialog#TickerChromeDialog QCheckBox {{
        color: #c8f0c8;
        spacing: 8px;
    }}
    QDialog#TickerChromeDialog QCheckBox::indicator {{
        width: 14px;
        height: 14px;
        border: 1px solid #3a6a3a;
        background: #0a120a;
    }}
    QDialog#TickerChromeDialog QCheckBox::indicator:checked {{
        background: #2a8a2a;
        border-color: #6acf6a;
    }}
    QDialog#TickerChromeDialog QPushButton {{
        background-color: #0e1a0e;
        color: #b8ffb8;
        border: 1px solid #3a6a3a;
        border-radius: 0;
        padding: 7px 16px;
        min-height: 22px;
    }}
    QDialog#TickerChromeDialog QPushButton:hover {{
        background-color: #152815;
        border-color: #5aaa5a;
        color: #e0ffe0;
    }}
    QDialog#TickerChromeDialog QPushButton:pressed {{
        background-color: #0a180a;
    }}
    QDialog#TickerChromeDialog QPushButton:disabled {{
        color: #4a6a4a;
        border-color: #1e3a1e;
    }}
    QDialog#TickerChromeDialog QDialogButtonBox QPushButton {{
        min-width: 88px;
    }}
    QDialog#TickerChromeDialog QHeaderView::section {{
        background-color: #0a120a;
        color: #9aca9a;
        border: 1px solid #1e3a1e;
        padding: 5px 8px;
    }}
    QDialog#TickerChromeDialog QTableWidget {{
        gridline-color: #1e3a1e;
        outline: none;
    }}
    QDialog#TickerChromeDialog QTableWidget::item {{
        padding: 4px;
    }}
    QDialog#TickerChromeDialog QScrollArea {{
        border: 1px solid #1e3a1e;
        background-color: rgba(6, 12, 6, 180);
    }}
    QDialog#TickerChromeDialog QScrollArea#SettingsPageScroll {{
        border: none;
        background: transparent;
    }}
    QDialog#TickerChromeDialog QAbstractScrollArea {{
        background-color: rgba(6, 12, 6, 180);
        border: none;
    }}
    QDialog#TickerChromeDialog QAbstractScrollArea::viewport {{
        background: transparent;
    }}
    QDialog#TickerChromeDialog QFormLayout > QLabel,
    QDialog#TickerChromeDialog QListWidget::item {{
        color: #c8f0c8;
    }}
    QDialog#TickerChromeDialog QListWidget::item:selected {{
        background-color: #1a4a1a;
    }}
    QDialog#TickerChromeDialog QScrollBar:vertical {{
        background: #050805;
        width: 10px;
        margin: 0;
    }}
    QDialog#TickerChromeDialog QScrollBar::handle:vertical {{
        background: #2a4a2a;
        min-height: 24px;
    }}
    QDialog#TickerChromeDialog QScrollBar::add-line:vertical,
    QDialog#TickerChromeDialog QScrollBar::sub-line:vertical {{
        height: 0;
    }}
    QDialog#TickerChromeDialog QScrollBar:horizontal {{
        background: #050805;
        height: 10px;
    }}
    QDialog#TickerChromeDialog QScrollBar::handle:horizontal {{
        background: #2a4a2a;
        min-width: 24px;
    }}
    QDialog#TickerChromeDialog QSlider::groove:horizontal {{
        height: 6px;
        background: #1a2a1a;
        border: 1px solid #1e3a1e;
    }}
    QDialog#TickerChromeDialog QSlider::handle:horizontal {{
        background: #6acf6a;
        width: 12px;
        margin: -5px 0;
        border: 1px solid #8aef8a;
    }}
    QDialog#TickerChromeDialog QSlider::sub-page:horizontal {{
        background: #1a4a1a;
    }}
    QDialog#TickerChromeDialog QToolTip {{
        background-color: #0a120a;
        color: #c8f0c8;
        border: 1px solid #3a6a3a;
    }}
    """


def _paint_ticker_led_backdrop(widget, painter):
    """Same black + green scanlines as the ticker bar face."""
    painter.fillRect(widget.rect(), QtGui.QColor(5, 8, 5, 252))
    painter.setPen(QtGui.QColor(20, 40, 20, 90))
    w = widget.width()
    for y in range(0, widget.height(), 3):
        painter.drawLine(0, y, w, y)


def _apply_ticker_dialog_chrome(dialog):
    """Opt-in green LED chrome. About and Settings use their own stylesheets."""
    dialog.setObjectName("TickerChromeDialog")
    dialog.setAttribute(QtCore.Qt.WA_StyledBackground, True)
    dialog.setStyleSheet(_ticker_dialog_stylesheet())


def _settings_dialog_stylesheet():
    """Readable UI face and neutral white-on-dark text for Settings only."""
    return """
    QDialog#SettingsDialog {
        background: transparent;
        color: #f2f2f2;
        font-family: "Segoe UI", "Segoe UI Variable", sans-serif;
        font-size: 11pt;
    }
    QDialog#SettingsDialog QWidget {
        font-family: "Segoe UI", "Segoe UI Variable", sans-serif;
        font-size: 11pt;
        color: #f2f2f2;
        background: transparent;
    }
    QDialog#SettingsDialog QLabel#TickerDialogHeader {
        color: #ffffff;
        font-size: 16pt;
        font-weight: 600;
        background: transparent;
    }
    QDialog#SettingsDialog QTabWidget::pane {
        border: 1px solid #2c2c2c;
        background-color: rgba(16, 16, 16, 220);
        top: -1px;
    }
    QDialog#SettingsDialog QTabBar::tab {
        background-color: #141414;
        color: #e4e4e4;
        font-size: 11pt;
        padding: 8px 16px;
        border: 1px solid #2c2c2c;
        margin-right: 2px;
        min-width: 72px;
    }
    QDialog#SettingsDialog QTabBar::tab:selected {
        background-color: #2a2a2a;
        color: #ffffff;
        border-bottom-color: #2a2a2a;
    }
    QDialog#SettingsDialog QTabBar::tab:hover {
        color: #ffffff;
    }
    QDialog#SettingsDialog QLabel {
        color: #f2f2f2;
        background: transparent;
    }
    QDialog#SettingsDialog QLabel:disabled {
        color: #8a8a8a;
    }
    QDialog#SettingsDialog QGroupBox {
        color: #ffffff;
        font-size: 12pt;
        border: 1px solid #333333;
        border-radius: 0;
        margin-top: 14px;
        padding-top: 12px;
        background-color: rgba(14, 14, 14, 170);
    }
    QDialog#SettingsDialog QGroupBox::title {
        subcontrol-origin: margin;
        left: 10px;
        padding: 0 6px;
        color: #ffffff;
        font-size: 12pt;
        font-weight: 600;
    }
    QDialog#SettingsDialog QLineEdit,
    QDialog#SettingsDialog QSpinBox,
    QDialog#SettingsDialog QComboBox,
    QDialog#SettingsDialog QListWidget,
    QDialog#SettingsDialog QTableWidget,
    QDialog#SettingsDialog QTextEdit,
    QDialog#SettingsDialog QPlainTextEdit {
        background-color: #121212;
        color: #f4f4f4;
        border: 1px solid #3a3a3a;
        border-radius: 0;
        padding: 3px 6px;
        selection-background-color: #3a3a3a;
        selection-color: #ffffff;
    }
    QDialog#SettingsDialog QLineEdit:disabled,
    QDialog#SettingsDialog QSpinBox:disabled,
    QDialog#SettingsDialog QComboBox:disabled,
    QDialog#SettingsDialog QListWidget:disabled,
    QDialog#SettingsDialog QTableWidget:disabled {
        color: #8a8a8a;
        background-color: #101010;
        border-color: #2a2a2a;
    }
    QDialog#SettingsDialog QComboBox::drop-down {
        border: none;
        width: 20px;
    }
    QDialog#SettingsDialog QComboBox QAbstractItemView {
        background-color: #161616;
        color: #f4f4f4;
        border: 1px solid #3a3a3a;
        selection-background-color: #3a3a3a;
        selection-color: #ffffff;
    }
    QDialog#SettingsDialog QCheckBox {
        color: #f2f2f2;
        spacing: 8px;
    }
    QDialog#SettingsDialog QCheckBox:disabled {
        color: #8a8a8a;
    }
    QDialog#SettingsDialog QCheckBox::indicator {
        width: 14px;
        height: 14px;
        border: 1px solid #6a6a6a;
        background: #121212;
    }
    QDialog#SettingsDialog QCheckBox::indicator:checked {
        background: #e6e6e6;
        border-color: #c8c8c8;
    }
    QDialog#SettingsDialog QCheckBox::indicator:disabled {
        border-color: #3a3a3a;
        background: #1a1a1a;
    }
    QDialog#SettingsDialog QCheckBox::indicator:checked:disabled {
        background: #6a6a6a;
        border-color: #4a4a4a;
    }
    QDialog#SettingsDialog QPushButton {
        background-color: #1a1a1a;
        color: #f4f4f4;
        border: 1px solid #3a3a3a;
        border-radius: 0;
        padding: 7px 16px;
        min-height: 22px;
    }
    QDialog#SettingsDialog QPushButton:hover {
        background-color: #262626;
        border-color: #5a5a5a;
        color: #ffffff;
    }
    QDialog#SettingsDialog QPushButton:pressed {
        background-color: #111111;
    }
    QDialog#SettingsDialog QPushButton:disabled {
        color: #8a8a8a;
        background-color: #141414;
        border-color: #2a2a2a;
    }
    QDialog#SettingsDialog QDialogButtonBox QPushButton {
        min-width: 88px;
    }
    QDialog#SettingsDialog QHeaderView::section {
        background-color: #161616;
        color: #f2f2f2;
        border: 1px solid #2c2c2c;
        padding: 5px 8px;
        font-size: 11pt;
    }
    QDialog#SettingsDialog QTableWidget {
        gridline-color: #2c2c2c;
        color: #f4f4f4;
        outline: none;
    }
    QDialog#SettingsDialog QTableWidget::item {
        color: #f4f4f4;
        padding: 4px;
    }
    QDialog#SettingsDialog QScrollArea {
        border: 1px solid #2c2c2c;
        background-color: rgba(12, 12, 12, 180);
    }
    QDialog#SettingsDialog QScrollArea#SettingsPageScroll {
        border: none;
        background: transparent;
    }
    QDialog#SettingsDialog QAbstractScrollArea {
        background-color: rgba(12, 12, 12, 180);
        border: none;
    }
    QDialog#SettingsDialog QAbstractScrollArea::viewport {
        background: transparent;
    }
    QDialog#SettingsDialog QListWidget::item {
        color: #f2f2f2;
    }
    QDialog#SettingsDialog QListWidget::item:selected {
        background-color: #3a3a3a;
        color: #ffffff;
    }
    QDialog#SettingsDialog QScrollBar:vertical {
        background: #101010;
        width: 10px;
        margin: 0;
    }
    QDialog#SettingsDialog QScrollBar::handle:vertical {
        background: #4a4a4a;
        min-height: 24px;
    }
    QDialog#SettingsDialog QScrollBar::add-line:vertical,
    QDialog#SettingsDialog QScrollBar::sub-line:vertical {
        height: 0;
    }
    QDialog#SettingsDialog QScrollBar:horizontal {
        background: #101010;
        height: 10px;
    }
    QDialog#SettingsDialog QScrollBar::handle:horizontal {
        background: #4a4a4a;
        min-width: 24px;
    }
    QDialog#SettingsDialog QSlider::groove:horizontal {
        height: 6px;
        background: #2a2a2a;
        border: 1px solid #333333;
    }
    QDialog#SettingsDialog QSlider::handle:horizontal {
        background: #e0e0e0;
        width: 12px;
        margin: -5px 0;
        border: 1px solid #9a9a9a;
    }
    QDialog#SettingsDialog QSlider::handle:horizontal:disabled {
        background: #6a6a6a;
        border-color: #4a4a4a;
    }
    QDialog#SettingsDialog QSlider::sub-page:horizontal {
        background: #5a5a5a;
    }
    QDialog#SettingsDialog QToolTip {
        background-color: #1a1a1a;
        color: #f4f4f4;
        border: 1px solid #3a3a3a;
    }
    """


def _apply_settings_dialog_chrome(dialog):
    """Settings only: Segoe UI and white text."""
    dialog.setObjectName("SettingsDialog")
    dialog.setAttribute(QtCore.Qt.WA_StyledBackground, True)
    ui_font = QtGui.QFont("Segoe UI", 11)
    dialog.setFont(ui_font)
    dialog.setStyleSheet(_settings_dialog_stylesheet())


def _about_dialog_stylesheet():
    """Segoe UI body on a neutral dark dialog. Ozone is the wordmark only."""
    fam = _ticker_ui_font_family().replace("\\", "\\\\").replace('"', '\\"')
    return f"""
    QDialog#AboutDialog {{
        background: transparent;
        color: #f2f2f2;
        font-family: "Segoe UI", "Segoe UI Variable", sans-serif;
        font-size: 11pt;
    }}
    QDialog#AboutDialog QWidget {{
        font-family: "Segoe UI", "Segoe UI Variable", sans-serif;
        font-size: 11pt;
        color: #f2f2f2;
        background: transparent;
    }}
    QDialog#AboutDialog QLabel#AboutTitle {{
        color: #ffffff;
        font-family: "{fam}";
        font-size: 36px;
        font-weight: 700;
        background: transparent;
    }}
    QDialog#AboutDialog QLabel {{
        color: #f2f2f2;
        background: transparent;
    }}
    QDialog#AboutDialog QLabel:disabled {{
        color: #8a8a8a;
    }}
    QDialog#AboutDialog QPushButton {{
        background-color: #1a1a1a;
        color: #f4f4f4;
        border: 1px solid #3a3a3a;
        border-radius: 0;
        padding: 7px 16px;
        min-height: 22px;
    }}
    QDialog#AboutDialog QPushButton:hover {{
        background-color: #262626;
        border-color: #5a5a5a;
        color: #ffffff;
    }}
    QDialog#AboutDialog QPushButton:pressed {{
        background-color: #111111;
    }}
    QDialog#AboutDialog QPushButton:disabled {{
        color: #8a8a8a;
        background-color: #141414;
        border-color: #2a2a2a;
    }}
    QDialog#AboutDialog QDialogButtonBox QPushButton {{
        min-width: 88px;
    }}
    QDialog#AboutDialog QToolTip {{
        background-color: #1a1a1a;
        color: #f4f4f4;
        border: 1px solid #3a3a3a;
    }}
    """


def _apply_about_dialog_chrome(dialog):
    """About only: Segoe UI body, white text, Ozone reserved for the title."""
    dialog.setObjectName("AboutDialog")
    dialog.setAttribute(QtCore.Qt.WA_StyledBackground, True)
    dialog.setFont(QtGui.QFont("Segoe UI", 11))
    dialog.setStyleSheet(_about_dialog_stylesheet())


class TickerChromeDialog(QtWidgets.QDialog):
    """QDialog with the ticker LED scanline backdrop."""

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        _paint_ticker_led_backdrop(self, painter)
        painter.end()
        super().paintEvent(event)


class AboutDialog(TickerChromeDialog):
    """About box: Ozone wordmark, Segoe UI body, same dark chrome as Settings."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("About NFL-TCKR")
        self.setModal(True)
        _apply_about_dialog_chrome(self)

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 16)
        root.setSpacing(10)
        # Minimum size tracks the labels and OK button, so the dialog opens
        # tall and wide enough for the full block with no scroll area.
        root.setSizeConstraint(QtWidgets.QLayout.SetMinimumSize)

        brand = QtWidgets.QLabel("NFL-TCKR")
        brand.setObjectName("AboutTitle")
        bf = QtGui.QFont(_ticker_ui_font_family())
        bf.setPixelSize(36)
        bf.setBold(True)
        brand.setFont(bf)
        brand.setAlignment(QtCore.Qt.AlignCenter)
        brand.setSizePolicy(
            QtWidgets.QSizePolicy.Preferred,
            QtWidgets.QSizePolicy.Fixed,
        )
        root.addWidget(brand)

        ver = QtWidgets.QLabel(f"v{VERSION}")
        ver.setAlignment(QtCore.Qt.AlignCenter)
        ver.setSizePolicy(
            QtWidgets.QSizePolicy.Preferred,
            QtWidgets.QSizePolicy.Fixed,
        )
        root.addWidget(ver)

        site = "https://krypdoh.github.io/NFL-TCKR"
        body = QtWidgets.QLabel(
            "Author: Paul R. Charovkine [krypdoh]<br>"
            "Copyright: 2026 All Rights Reserved<br><br>"
            f'Website: <a href="{site}" style="color:#f4f4f4;">{site}</a>'
        )
        body.setFont(QtGui.QFont("Segoe UI", 11))
        body.setTextFormat(QtCore.Qt.RichText)
        body.setOpenExternalLinks(True)
        body.setTextInteractionFlags(QtCore.Qt.TextBrowserInteraction)
        body.setWordWrap(False)
        body.setAlignment(QtCore.Qt.AlignCenter)
        # QLabel's rich-text hint is the raw string width; margin keeps
        # the URL glyphs inside the label instead of on the clip edge.
        body.setMargin(10)
        body.setSizePolicy(
            QtWidgets.QSizePolicy.Preferred,
            QtWidgets.QSizePolicy.Fixed,
        )
        root.addWidget(body)

        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok)
        buttons.accepted.connect(self.accept)
        root.addWidget(buttons)
        self.adjustSize()


class _SettingsPageScroll(QtWidgets.QScrollArea):
    """Keep a settings page at its layout height so rows are not compressed."""

    def __init__(self, page, object_name="SettingsPageScroll"):
        super().__init__()
        self._fitting = False
        self.setObjectName(object_name)
        self.setWidgetResizable(False)
        self.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
        lay = page.layout()
        if lay is not None:
            lay.setSizeConstraint(QtWidgets.QLayout.SetMinimumSize)
        page.setSizePolicy(
            QtWidgets.QSizePolicy.Preferred,
            QtWidgets.QSizePolicy.Minimum,
        )
        self.setWidget(page)

    def _fit_page(self):
        page = self.widget()
        if page is None:
            return
        for _ in range(4):
            min_w = max(page.minimumSizeHint().width(), page.minimumWidth())
            width = max(self.viewport().width(), min_w)
            if page.hasHeightForWidth():
                height = page.heightForWidth(width)
            else:
                height = page.sizeHint().height()
            height = max(height, page.minimumSizeHint().height(), page.minimumHeight())
            target = QtCore.QSize(width, height)
            if page.size() == target:
                return
            page.resize(target)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._fitting:
            return
        self._fitting = True
        try:
            self._fit_page()
        finally:
            self._fitting = False

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_page()


class SettingsDialog(TickerChromeDialog):
    """Settings dialog with General, Shortcuts, Team Colors, and Network tabs."""

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("NFL-TCKR Settings")
        self.setMinimumSize(780, 520)
        self.settings = dict(settings)
        self.color_buttons = {}
        self._td_sound_files = {}
        self._td_file_edits = {}
        self._shortcuts_table = None
        self._fitting_shortcuts = False
        _apply_settings_dialog_chrome(self)

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 12)
        root.setSpacing(10)

        header = QtWidgets.QLabel("NFL-TCKR  ·  SETTINGS")
        header.setObjectName("TickerDialogHeader")
        root.addWidget(header)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self._create_general_tab(), "General")
        self.tabs.addTab(self._create_sounds_tab(), "Sounds")
        self.tabs.addTab(self._create_leaders_tab(), "Leaders")
        self.tabs.addTab(self._create_shortcuts_tab(), "Shortcuts")
        self.tabs.addTab(self._create_team_colors_tab(), "Team Colors")
        self.tabs.addTab(self._create_network_tab(), "Network")
        root.addWidget(self.tabs)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def showEvent(self, event):
        super().showEvent(event)
        QtCore.QTimer.singleShot(0, self._fit_shortcuts_table)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_shortcuts_table()

    def done(self, result):
        parent = self.parent()
        stop = getattr(parent, "_stop_td_preview", None)
        if stop is not None:
            stop()
        super().done(result)

    def _settings_scroll(self, page):
        """Keep row spacing. A shorter window scrolls instead of compressing rows."""
        return _SettingsPageScroll(page)

    def _create_general_tab(self):
        widget = QtWidgets.QWidget()
        layout = QtWidgets.QFormLayout(widget)
        layout.setVerticalSpacing(10)
        layout.setHorizontalSpacing(18)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setFormAlignment(QtCore.Qt.AlignLeft | QtCore.Qt.AlignTop)
        settings = self.settings

        self.speed = QtWidgets.QSpinBox()
        self.speed.setRange(1, 30)
        self.speed.setValue(int(settings.get("speed", 5)))
        layout.addRow("Scroll speed:", self.speed)

        self.update_iv = QtWidgets.QSpinBox()
        self.update_iv.setRange(5, 120)
        self.update_iv.setSuffix(" s")
        self.update_iv.setValue(int(settings.get("update_interval", 15)))
        layout.addRow("Update interval:", self.update_iv)

        self.ticker_height_spin = QtWidgets.QSpinBox()
        self.ticker_height_spin.setRange(48, 160)
        self.ticker_height_spin.setValue(int(settings.get("ticker_height", 72)))
        layout.addRow("Ticker height:", self.ticker_height_spin)

        self.docked = QtWidgets.QCheckBox("Docked (reserve desktop space)")
        self.docked.setChecked(settings.get("docked", True))
        self.docked.setToolTip(
            "When checked, registers as a Windows AppBar so other windows and "
            "sister tickers do not draw under the bar. Uncheck for a floating "
            "always-on-top ticker (no desktop reservation)."
        )
        layout.addRow(self.docked)

        self.display_mode = QtWidgets.QComboBox()
        self.display_mode.addItem("Single display", "single")
        self.display_mode.addItem("Clone on each selected", "clone")
        self.display_mode.addItem("Continuous span across selected", "span")
        saved_mode = str(settings.get("display_mode") or "single").strip().lower()
        mode_idx = self.display_mode.findData(saved_mode)
        self.display_mode.setCurrentIndex(mode_idx if mode_idx >= 0 else 0)
        self.display_mode.setToolTip(
            "Single: one bar on one display.\n"
            "Clone: identical bars on every checked display.\n"
            "Span: one continuous scroll path left-to-right across checked displays."
        )
        layout.addRow("Display placement:", self.display_mode)

        screens = list(QtWidgets.QApplication.screens() or [])
        selected = set()
        for raw in settings.get("monitor_indexes") or [settings.get("monitor_index", 0)]:
            try:
                selected.add(int(raw))
            except (TypeError, ValueError):
                pass
        if not selected:
            selected = {0}
        if saved_mode == "single":
            selected = {min(selected)}

        self._display_checks = []
        display_box = QtWidgets.QWidget()
        display_col = QtWidgets.QVBoxLayout(display_box)
        display_col.setContentsMargins(0, 0, 0, 0)
        display_col.setSpacing(4)
        if not screens:
            display_col.addWidget(QtWidgets.QLabel("No displays detected."))
        for i, screen in enumerate(screens):
            cb = QtWidgets.QCheckBox(_screen_label(screen, i))
            cb.setChecked(i in selected)
            cb.setProperty("monitor_index", i)
            cb.toggled.connect(self._on_display_check_toggled)
            self._display_checks.append(cb)
            display_col.addWidget(cb)
        layout.addRow("Displays:", display_box)
        self.display_mode.currentIndexChanged.connect(self._on_display_mode_changed)
        self._sync_display_checks_for_mode()

        follow_box = QtWidgets.QListWidget()
        follow_box.setSelectionMode(QtWidgets.QAbstractItemView.NoSelection)
        follow_box.setMaximumHeight(140)
        saved_follow = {
            str(n).strip().lower()
            for n in (settings.get("follow_teams") or [])
            if str(n).strip()
        }
        for nick in sorted(NFL_TEAM_COLORS):
            item = QtWidgets.QListWidgetItem(nick)
            item.setFlags(item.flags() | QtCore.Qt.ItemIsUserCheckable)
            item.setCheckState(
                QtCore.Qt.Checked if nick.lower() in saved_follow else QtCore.Qt.Unchecked
            )
            follow_box.addItem(item)
        follow_box.setToolTip(
            "Check one or more teams. F cycles Follow games and pauses; "
            "F again advances, or P resumes."
        )
        self.follow_teams_list = follow_box
        layout.addRow("Follow Teams:", follow_box)

        self.follow_alerts_only = QtWidgets.QCheckBox(
            "Scoring alerts only for Follow teams"
        )
        self.follow_alerts_only.setChecked(bool(settings.get("follow_alerts_only", True)))
        self.follow_alerts_only.setToolTip(
            "When Follow teams are set, skip scoring banners for other teams"
        )
        layout.addRow(self.follow_alerts_only)

        self.follow_score_toasts = QtWidgets.QCheckBox(
            "Windows toast when a Follow team scores"
        )
        self.follow_score_toasts.setChecked(
            bool(settings.get("follow_score_toasts", False))
        )
        layout.addRow(self.follow_score_toasts)

        self.big_play_alerts = QtWidgets.QCheckBox(
            "Big play alerts for followed teams"
        )
        self.big_play_alerts.setChecked(bool(settings.get("big_play_alerts", True)))
        self.big_play_alerts.setToolTip(
            "Banner when a Follow team forces or loses a turnover, faces a "
            "4th-down scrimmage try, or gains 20+ yards. No TD song. "
            "Scoring plays stay on the scoring banner only."
        )
        layout.addRow(self.big_play_alerts)

        self.standings_when_idle = QtWidgets.QCheckBox(
            "Show division standings when no live games"
        )
        self.standings_when_idle.setChecked(
            bool(settings.get("standings_when_idle", True))
        )
        self.standings_when_idle.setToolTip(
            "Append AFC/NFC division cards (Follow divisions only when set)"
        )
        layout.addRow(self.standings_when_idle)

        self.auto_hide_empty = QtWidgets.QCheckBox(
            "Roll up when the slate has no games"
        )
        self.auto_hide_empty.setChecked(bool(settings.get("auto_hide_empty", True)))
        self.auto_hide_empty.setToolTip(
            "Hide to a 2px top strip; hover there for 2 seconds to restore"
        )
        layout.addRow(self.auto_hide_empty)

        # Background transparency: 0% = solid bar, 100% = fully see-through
        opacity = max(0, min(255, int(settings.get("background_opacity", 230))))
        bg_tr_pct = int(round((255 - opacity) * 100 / 255))
        self.transparency = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.transparency.setRange(0, 100)
        self.transparency.setValue(bg_tr_pct)
        self.transparency.setToolTip(
            "Background only — 0% = solid  ·  100% = fully transparent"
        )
        self.transparency.setMinimumWidth(160)
        self._transparency_label = QtWidgets.QLabel(f"{bg_tr_pct}%")
        self._transparency_label.setFixedWidth(40)
        self.transparency.valueChanged.connect(
            lambda v: self._transparency_label.setText(f"{v}%")
        )
        _tr_row = QtWidgets.QHBoxLayout()
        _tr_row.addWidget(self.transparency)
        _tr_row.addWidget(self._transparency_label)
        layout.addRow("Background transparency:", _tr_row)

        # Content transparency: scores, logos, names, QB lines, etc.
        content_op = max(0, min(255, int(settings.get("content_opacity", 255))))
        content_tr_pct = int(round((255 - content_op) * 100 / 255))
        self.content_transparency = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.content_transparency.setRange(0, 100)
        self.content_transparency.setValue(content_tr_pct)
        self.content_transparency.setToolTip(
            "Scores, logos, names, stats — 0% = solid  ·  100% = fully transparent"
        )
        self.content_transparency.setMinimumWidth(160)
        self._content_tr_label = QtWidgets.QLabel(f"{content_tr_pct}%")
        self._content_tr_label.setFixedWidth(40)
        self.content_transparency.valueChanged.connect(
            lambda v: self._content_tr_label.setText(f"{v}%")
        )
        _ctr_row = QtWidgets.QHBoxLayout()
        _ctr_row.addWidget(self.content_transparency)
        _ctr_row.addWidget(self._content_tr_label)
        layout.addRow("Content transparency:", _ctr_row)

        self.font_combo = QtWidgets.QComboBox()
        _fill_font_combo(self.font_combo, _ticker_font_request(settings))
        self.font_combo.setToolTip("Team names, scores, and clock. Bundled fonts/ faces.")
        layout.addRow("Ticker font:", self.font_combo)

        self.name_mode = QtWidgets.QComboBox()
        self.name_mode.addItem("Team Name (e.g. Giants)", "nickname")
        self.name_mode.addItem("City + Team (e.g. New York Giants)", "city")
        self.name_mode.addItem("City (e.g. New York)", "city_only")
        self.name_mode.addItem("Abbreviation (e.g. NYG)", "abbrev")
        if settings.get("use_city_abbreviations"):
            self.name_mode.setCurrentIndex(3)
        elif settings.get("show_city_only"):
            self.name_mode.setCurrentIndex(2)
        elif settings.get("show_team_cities"):
            self.name_mode.setCurrentIndex(1)
        else:
            self.name_mode.setCurrentIndex(0)
        layout.addRow("Team name display:", self.name_mode)

        self.show_lp = QtWidgets.QCheckBox("Show last play")
        self.show_lp.setChecked(
            settings.get("show_last_play", True)
            and not settings.get("show_drive_summary", False)
        )
        self.show_lp.setToolTip("Bottom center row: the most recent play text")
        layout.addRow(self.show_lp)

        self.show_drive = QtWidgets.QCheckBox("Show drive summary")
        self.show_drive.setChecked(settings.get("show_drive_summary", False))
        self.show_drive.setToolTip("Bottom center row: current drive plays and yards")
        layout.addRow(self.show_drive)

        def _bottom_row_exclusive(checked, other):
            if checked and other.isChecked():
                other.blockSignals(True)
                other.setChecked(False)
                other.blockSignals(False)

        self.show_lp.toggled.connect(
            lambda checked: _bottom_row_exclusive(checked, self.show_drive)
        )
        self.show_drive.toggled.connect(
            lambda checked: _bottom_row_exclusive(checked, self.show_lp)
        )

        self.show_qb = QtWidgets.QCheckBox("Show QB stats")
        self.show_qb.setChecked(settings.get("show_qb_stats", True))
        layout.addRow(self.show_qb)

        self.show_ball = QtWidgets.QCheckBox("Show ball-on")
        self.show_ball.setChecked(settings.get("show_ball_on", True))
        layout.addRow(self.show_ball)

        self.show_poss = QtWidgets.QCheckBox("Show possession icon")
        self.show_poss.setChecked(settings.get("show_possession", True))
        layout.addRow(self.show_poss)

        self.glow_names = QtWidgets.QCheckBox("Glow team names")
        self.glow_names.setChecked(settings.get("glow_team_names", False))
        self.glow_names.setToolTip("Soft glow behind team names (uses team color)")
        layout.addRow(self.glow_names)

        self.glow_all = QtWidgets.QCheckBox("Glow all items")
        self.glow_all.setChecked(settings.get("glow_all", False))
        self.glow_all.setToolTip(
            "Glow behind scores, stats, and center text; logos get a faint white glow"
        )
        layout.addRow(self.glow_all)

        self.finals = QtWidgets.QCheckBox("Include final games")
        self.finals.setChecked(settings.get("include_final_games", True))
        layout.addRow(self.finals)

        self.postgame = QtWidgets.QCheckBox("Include Post-Game Stats")
        self.postgame.setChecked(settings.get("include_postgame_stats", False))
        self.postgame.setToolTip(
            "After each final score, scroll away then home PASS/RUSH/REC/SACKS/TACKLE leaders"
        )
        layout.addRow(self.postgame)

        self.postgame_font_combo = QtWidgets.QComboBox()
        _fill_font_combo(self.postgame_font_combo, _postgame_font_request(settings))
        self.postgame_font_combo.setToolTip(
            "Typeface for the post-game PASS/RUSH/REC line. Size stays 2× the down line."
        )
        self.postgame_font_combo.setEnabled(self.postgame.isChecked())
        self.postgame.toggled.connect(self.postgame_font_combo.setEnabled)
        layout.addRow("Post-game stats font:", self.postgame_font_combo)

        self.scheduled = QtWidgets.QCheckBox("Include scheduled games")
        self.scheduled.setChecked(settings.get("include_scheduled_games", True))
        layout.addRow(self.scheduled)

        self.live_only = QtWidgets.QCheckBox("Live games only")
        self.live_only.setChecked(settings.get("live_games_only", False))
        layout.addRow(self.live_only)

        return self._settings_scroll(widget)

    def _create_sounds_tab(self):
        """TD music enable, volume, and per-team clip (built-in or custom)."""
        widget = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(widget)
        layout.setAlignment(QtCore.Qt.AlignTop)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)
        settings = self.settings
        _normalize_sound_settings(settings)

        intro = QtWidgets.QLabel(
            "Touchdown music plays for 8 seconds and fades out over the last "
            "second. Pick a custom mp3 or wav per team, or leave the built-in "
            "clip in audio/td/."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.play_td_music = QtWidgets.QCheckBox("Play Team's TD Music")
        self.play_td_music.setChecked(bool(settings.get("play_td_music", False)))
        self.play_td_music.setToolTip(
            "On a touchdown, play that team's clip for 8 seconds "
            "(fades from 7s–8s) at the volume below. Custom file when set "
            "and the file exists; otherwise audio/td/{Team}.mp3."
        )
        layout.addWidget(self.play_td_music)

        volume = _td_music_volume_pct(settings)
        self.td_volume = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.td_volume.setRange(0, 100)
        self.td_volume.setValue(volume)
        self.td_volume.setMinimumWidth(160)
        self.td_volume.setToolTip("0 is silent. Applies to touchdowns and preview.")
        self._td_volume_label = QtWidgets.QLabel(f"{volume}")
        self._td_volume_label.setFixedWidth(40)
        self.td_volume.valueChanged.connect(
            lambda v: self._td_volume_label.setText(f"{v}")
        )
        vol_row = QtWidgets.QHBoxLayout()
        vol_row.addWidget(self.td_volume)
        vol_row.addWidget(self._td_volume_label)
        vol_form = QtWidgets.QFormLayout()
        vol_form.setContentsMargins(0, 0, 0, 0)
        vol_form.setHorizontalSpacing(18)
        vol_form.addRow("Sounds Volume:", vol_row)
        layout.addLayout(vol_form)

        hint = QtWidgets.QLabel(
            "Preview plays the resolved file at this volume and does not show a banner."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self._td_sound_files = dict(settings.get("td_sound_files") or {})
        self._td_file_edits = {}
        grid_host = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(grid_host)
        grid.setContentsMargins(0, 4, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(2, 1)
        headers = ("Team", "", "File", "", "")
        for col, text in enumerate(headers):
            if not text:
                continue
            label = QtWidgets.QLabel(text)
            label.setStyleSheet("font-weight: 600;")
            grid.addWidget(label, 0, col)
        play_icon = self.style().standardIcon(QtWidgets.QStyle.SP_MediaPlay)
        for row, nick in enumerate(_all_team_nicks(), start=1):
            name = QtWidgets.QLabel(nick)
            name.setMinimumWidth(108)
            preview = QtWidgets.QPushButton()
            preview.setIcon(play_icon)
            preview.setFixedSize(36, 32)
            preview.setStyleSheet(
                "QPushButton { padding: 2px; min-height: 0px; min-width: 0px; "
                "background-color: #1a1a1a; color: #f4f4f4; "
                "border: 1px solid #3a3a3a; }"
                "QPushButton:hover { background-color: #262626; "
                "border-color: #5a5a5a; }"
            )
            preview.setToolTip(f"Preview {nick}")
            preview.clicked.connect(
                lambda _checked=False, n=nick: self._preview_td_sound(n)
            )
            path_edit = QtWidgets.QLineEdit()
            path_edit.setReadOnly(True)
            custom_btn = QtWidgets.QPushButton("Custom…")
            custom_btn.setToolTip("Choose an mp3 or wav for this team")
            custom_btn.clicked.connect(
                lambda _checked=False, n=nick: self._choose_td_sound(n)
            )
            clear_btn = QtWidgets.QPushButton("Clear")
            clear_btn.setToolTip("Use the built-in audio/td clip")
            clear_btn.clicked.connect(
                lambda _checked=False, n=nick: self._clear_td_sound(n)
            )
            self._td_file_edits[nick] = path_edit
            grid.addWidget(name, row, 0)
            grid.addWidget(preview, row, 1, QtCore.Qt.AlignCenter)
            grid.addWidget(path_edit, row, 2)
            grid.addWidget(custom_btn, row, 3)
            grid.addWidget(clear_btn, row, 4)
            self._refresh_td_sound_row(nick)
        layout.addWidget(grid_host)
        return self._settings_scroll(widget)

    def _effective_td_path_for_row(self, nick):
        custom = _custom_td_sound_path(nick, self._td_sound_files)
        if custom and os.path.isfile(custom):
            return custom, custom, ""
        builtin = _builtin_td_display_path(nick)
        note = ""
        if custom:
            note = f"Custom file not found:\n{custom}\nPlayback uses the built-in clip."
        return builtin, builtin, note

    def _refresh_td_sound_row(self, nick):
        edit = self._td_file_edits.get(nick)
        if edit is None:
            return
        shown, tip, missing = self._effective_td_path_for_row(nick)
        edit.setText(shown)
        edit.setToolTip(missing or tip or shown)

    def _preview_td_sound(self, nick):
        parent = self.parent()
        play = getattr(parent, "_play_td_music", None)
        if play is None:
            return
        path, _tip, _missing = self._effective_td_path_for_row(nick)
        play(
            nick,
            path=path,
            volume_pct=int(self.td_volume.value()),
            preview=True,
        )

    def _choose_td_sound(self, nick):
        current = _custom_td_sound_path(nick, self._td_sound_files)
        start = current if current else TD_CLIPS_DIR
        if os.path.isfile(start):
            start = os.path.dirname(start)
        path, _filt = QtWidgets.QFileDialog.getOpenFileName(
            self,
            f"TD sound for {nick}",
            start,
            "Audio (*.mp3 *.wav)",
        )
        if not path:
            return
        if os.path.splitext(path)[1].lower() not in (".mp3", ".wav"):
            return
        self._td_sound_files[nick] = path
        self._refresh_td_sound_row(nick)

    def _clear_td_sound(self, nick):
        self._td_sound_files.pop(nick, None)
        self._refresh_td_sound_row(nick)

    def _leaders_mode_combo(self, saved_mode):
        combo = QtWidgets.QComboBox()
        combo.addItem("Do not show", _LEADER_SHOW_OFF)
        combo.addItem("Show during live games", _LEADER_SHOW_LIVE)
        combo.addItem("Show when no live games are running", _LEADER_SHOW_IDLE)
        idx = combo.findData(str(saved_mode or _LEADER_SHOW_OFF))
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        return combo

    def _create_leaders_tab(self):
        """Weekly + season PASS/RUSH/REC league leaders."""
        widget = QtWidgets.QWidget()
        root = QtWidgets.QVBoxLayout(widget)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(12)
        settings = self.settings
        _normalize_leaders_settings(settings)

        note = QtWidgets.QLabel(
            "League leaders appear after the game cards on the ticker. "
            "Weekly leaders are taken from this week's scoreboard; season "
            "leaders come from ESPN season stats."
        )
        note.setWordWrap(True)
        root.addWidget(note)

        def _scope_group(title, prefix):
            box = QtWidgets.QGroupBox(title)
            form = QtWidgets.QFormLayout(box)
            form.setVerticalSpacing(10)
            form.setHorizontalSpacing(18)
            form.setFormAlignment(QtCore.Qt.AlignLeft | QtCore.Qt.AlignTop)
            mode = self._leaders_mode_combo(settings.get(f"{prefix}_mode"))
            setattr(self, f"{prefix}_mode", mode)
            form.addRow("Show:", mode)

            top_n = QtWidgets.QSpinBox()
            top_n.setRange(1, 5)
            top_n.setValue(int(settings.get(f"{prefix}_top_n", 3)))
            top_n.setToolTip("How many top players to list for each category")
            setattr(self, f"{prefix}_top_n", top_n)
            form.addRow("Top players:", top_n)

            cats = QtWidgets.QHBoxLayout()
            for cat, label in (
                ("passing", "Passing"),
                ("rushing", "Rushing"),
                ("receiving", "Receiving"),
            ):
                cb = QtWidgets.QCheckBox(label)
                cb.setChecked(bool(settings.get(f"{prefix}_{cat}", True)))
                setattr(self, f"{prefix}_{cat}", cb)
                cats.addWidget(cb)
            cats.addStretch(1)
            form.addRow("Categories:", cats)
            return box

        root.addWidget(_scope_group("Weekly leaders", "weekly_leaders"))
        root.addWidget(_scope_group("Season leaders", "season_leaders"))
        return self._settings_scroll(widget)

    def _create_shortcuts_tab(self):
        """Read-only list of keys that work while the ticker is focused."""
        widget = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(widget)
        layout.setContentsMargins(12, 12, 12, 12)
        note = QtWidgets.QLabel(
            "These keys work while the ticker is the active window. "
            "Follow Teams are chosen on the General tab. "
            "Big-play alerts for those teams are on General too."
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        rows = [
            ("P", "Pause or resume"),
            ("Space", "Pause or resume"),
            ("T", "Start the scroll from the beginning"),
            ("R", "Replay the last scoring banner and TD song"),
            (
                "F",
                "Cycle Follow team games and pause. F advances; F/P resumes when done.",
            ),
            ("G", "Toggle post-game stats for this session (does not save settings)"),
            ("H", "Hide / show the ticker (roll up). Hover top 2s or H again to restore"),
            ("A", "Test TD music: play next team song (cycles through the roster)"),
            ("L", "Jump to Leaders on the ticker (no-op if Leaders are not showing)"),
            ("+", "Increase scroll speed"),
            ("−", "Decrease scroll speed"),
            ("S", "Open settings"),
            ("Q", "Quit"),
        ]
        table = QtWidgets.QTableWidget(len(rows), 2)
        table.setHorizontalHeaderLabels(["Key", "Action"])
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        table.setSelectionMode(QtWidgets.QAbstractItemView.NoSelection)
        table.setFocusPolicy(QtCore.Qt.NoFocus)
        table.setShowGrid(False)
        for row, (key, action) in enumerate(rows):
            key_item = QtWidgets.QTableWidgetItem(key)
            key_item.setTextAlignment(QtCore.Qt.AlignCenter)
            table.setItem(row, 0, key_item)
            table.setItem(row, 1, QtWidgets.QTableWidgetItem(action))
        table.horizontalHeader().setStretchLastSection(True)
        table.resizeColumnsToContents()
        table.setColumnWidth(0, 72)
        table.setWordWrap(True)
        table.setSizeAdjustPolicy(QtWidgets.QAbstractScrollArea.AdjustToContents)
        table.setSizePolicy(
            QtWidgets.QSizePolicy.Expanding,
            QtWidgets.QSizePolicy.Minimum,
        )
        table.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        table.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self._shortcuts_table = table
        self._apply_shortcuts_table_height(table)
        layout.addWidget(table)
        return self._settings_scroll(widget)

    def _apply_shortcuts_table_height(self, table):
        """Ask for every shortcut row. The page scrolls if the window is shorter."""
        header = table.horizontalHeader()
        header_h = header.height()
        if header_h < 8:
            header_h = header.sizeHint().height()
        if header_h < 8:
            header_h = table.fontMetrics().height() + 16
        total = header_h + (table.frameWidth() * 2) + 6
        fallback_row = table.fontMetrics().height() + 14
        for r in range(table.rowCount()):
            rh = table.rowHeight(r)
            hint = table.sizeHintForRow(r)
            if hint > rh:
                rh = hint
            if rh < 8:
                rh = fallback_row
            total += rh
        table.setMinimumHeight(total)
        return total

    def _fit_shortcuts_table(self):
        table = self._shortcuts_table
        if table is None or self._fitting_shortcuts:
            return
        width = table.viewport().width()
        if width < 80:
            width = table.width()
        if width < 80:
            return
        self._fitting_shortcuts = True
        try:
            table.resizeRowsToContents()
            self._apply_shortcuts_table_height(table)
            scroll = table.parentWidget()
            while scroll is not None and not isinstance(scroll, _SettingsPageScroll):
                scroll = scroll.parentWidget()
            if scroll is not None:
                scroll._fit_page()
        finally:
            self._fitting_shortcuts = False

    def _create_team_colors_tab(self):
        """AFC left / NFC right — Primary / Secondary / Tertiary / Custom per team."""
        widget = QtWidgets.QWidget()
        outer = QtWidgets.QVBoxLayout(widget)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(10)

        info = QtWidgets.QLabel(
            "Choose Primary, Secondary, or Tertiary from the official palette, "
            "or Custom for any hex. Applied to team names and scoring flash."
        )
        info.setWordWrap(True)
        outer.addWidget(info)

        reset_btn = QtWidgets.QPushButton("Reset All to Defaults")
        reset_btn.clicked.connect(self.reset_team_colors)
        outer.addWidget(reset_btn)

        custom_colors = self.settings.get("team_colors", {})
        self.color_buttons = {}

        def make_color_row(team):
            palette = NFL_TEAM_COLORS.get(team, ["#FFFFFF", "#FFFFFF", "#FFFFFF"])
            stored = custom_colors.get(team)

            if isinstance(stored, int) and 0 <= stored <= 2:
                init_slot = stored
                init_hex = palette[stored] if stored < len(palette) else palette[0]
            elif isinstance(stored, str) and stored.startswith("#"):
                init_slot = 3
                init_hex = stored
            else:
                init_slot = 0
                init_hex = palette[0]

            slot_combo = QtWidgets.QComboBox()
            slot_combo.setFixedWidth(106)
            slot_combo.addItems(["Primary", "Secondary", "Tertiary", "Custom"])
            slot_combo.setCurrentIndex(init_slot)

            swatch_color = palette[init_slot] if init_slot < 3 else init_hex
            color_btn = QtWidgets.QPushButton()
            color_btn.setFixedSize(28, 22)
            color_btn.setStyleSheet(
                f"background-color: {swatch_color}; border: 1px solid #555555;"
            )
            color_btn.setEnabled(init_slot == 3)
            color_btn.clicked.connect(lambda checked, t=team: self.pick_team_color(t))

            hex_input = QtWidgets.QLineEdit(init_hex)
            hex_input.setMaxLength(7)
            hex_input.setFixedWidth(68)
            hex_input.setEnabled(init_slot == 3)
            hex_input.textChanged.connect(
                lambda text, t=team: self.update_team_color_preview(t, text)
            )

            self.color_buttons[team] = {
                "slot_combo": slot_combo,
                "button": color_btn,
                "input": hex_input,
                "color": swatch_color,
            }
            slot_combo.currentIndexChanged.connect(
                lambda i, t=team: self._on_team_slot_changed(t, i)
            )

            row = QtWidgets.QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(4)
            row.addWidget(slot_combo)
            row.addWidget(color_btn)
            row.addWidget(hex_input)
            row.addStretch()
            return row

        scroll_widget = QtWidgets.QWidget()
        cols = QtWidgets.QGridLayout(scroll_widget)
        cols.setContentsMargins(4, 4, 4, 4)
        cols.setHorizontalSpacing(10)
        cols.setVerticalSpacing(6)
        cols.setColumnStretch(0, 1)
        cols.setColumnStretch(1, 1)

        for row_i, ((afc_div, afc_teams), (nfc_div, nfc_teams)) in enumerate(
            zip(AFC_DIVISIONS, NFC_DIVISIONS)
        ):
            for col_i, (div_name, teams) in enumerate(
                [(afc_div, afc_teams), (nfc_div, nfc_teams)]
            ):
                grp = QtWidgets.QGroupBox(div_name)
                form = QtWidgets.QFormLayout(grp)
                form.setContentsMargins(8, 12, 8, 8)
                form.setVerticalSpacing(8)
                form.setHorizontalSpacing(8)
                form.setFormAlignment(QtCore.Qt.AlignLeft | QtCore.Qt.AlignTop)
                for team in teams:
                    form.addRow(f"{team}:", make_color_row(team))
                cols.addWidget(grp, row_i, col_i)

        outer.addWidget(scroll_widget)
        return self._settings_scroll(widget)

    def pick_team_color(self, team):
        widgets = self.color_buttons.get(team)
        if not widgets:
            return
        if widgets["slot_combo"].currentIndex() != 3:
            widgets["slot_combo"].setCurrentIndex(3)
        color = QtWidgets.QColorDialog.getColor(
            QtGui.QColor(widgets["color"]), self, f"Choose color for {team}"
        )
        if color.isValid():
            hex_color = color.name()
            widgets["color"] = hex_color
            widgets["input"].setText(hex_color)
            widgets["button"].setStyleSheet(
                f"background-color: {hex_color}; border: 1px solid #555555;"
            )

    def update_team_color_preview(self, team, hex_color):
        if hex_color.startswith("#") and len(hex_color) == 7:
            try:
                QtGui.QColor(hex_color)
                widgets = self.color_buttons.get(team)
                if widgets:
                    widgets["color"] = hex_color
                    widgets["button"].setStyleSheet(
                        f"background-color: {hex_color}; border: 1px solid #555555;"
                    )
            except Exception:
                pass

    def _on_team_slot_changed(self, team, index):
        widgets = self.color_buttons.get(team)
        if not widgets:
            return
        palette = NFL_TEAM_COLORS.get(team, ["#FFFFFF", "#FFFFFF", "#FFFFFF"])
        is_custom = index == 3
        widgets["button"].setEnabled(is_custom)
        widgets["input"].setEnabled(is_custom)
        if not is_custom:
            color = palette[index] if index < len(palette) else palette[0]
            widgets["color"] = color
            widgets["button"].setStyleSheet(
                f"background-color: {color}; border: 1px solid #555555;"
            )
        else:
            cur = widgets["input"].text()
            if cur.startswith("#") and len(cur) == 7:
                widgets["color"] = cur
                widgets["button"].setStyleSheet(
                    f"background-color: {cur}; border: 1px solid #555555;"
                )

    def reset_team_colors(self):
        reply = QtWidgets.QMessageBox.question(
            self,
            "Reset Team Colors",
            "Reset all team colors to NFL defaults?",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No,
        )
        if reply != QtWidgets.QMessageBox.Yes:
            return
        for team, widgets in self.color_buttons.items():
            primary = NFL_TEAM_COLORS.get(team, ["#FFFFFF"])[0]
            widgets["slot_combo"].setCurrentIndex(0)
            widgets["color"] = primary
            widgets["input"].setText(primary)

    def _create_network_tab(self):
        widget = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(widget)
        layout.setAlignment(QtCore.Qt.AlignTop)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(14)

        intro = QtWidgets.QLabel(
            "Proxy and certificate settings for ESPN fetches. Applied when you "
            "click OK. Enable a proxy for corporate networks; optionally pick a "
            ".pem/.crt if SSL inspection uses a private CA."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        proxy_group = QtWidgets.QGroupBox("Proxy")
        proxy_form = QtWidgets.QFormLayout(proxy_group)
        proxy_form.setContentsMargins(10, 12, 10, 10)
        proxy_form.setSpacing(8)
        proxy_form.setFormAlignment(QtCore.Qt.AlignLeft | QtCore.Qt.AlignTop)

        self.use_proxy_check = QtWidgets.QCheckBox("Enable Proxy")
        self.use_proxy_check.setChecked(bool(self.settings.get("use_proxy", False)))
        proxy_form.addRow(self.use_proxy_check)

        self.proxy_url_edit = QtWidgets.QLineEdit(
            normalize_proxy_url(self.settings.get("proxy", ""))
        )
        self.proxy_url_edit.setPlaceholderText("http://proxy.example.com:8080")
        self.proxy_url_edit.setEnabled(self.use_proxy_check.isChecked())
        self.use_proxy_check.toggled.connect(self.proxy_url_edit.setEnabled)
        proxy_form.addRow("Proxy URL:", self.proxy_url_edit)
        layout.addWidget(proxy_group)

        cert_group = QtWidgets.QGroupBox("SSL Certificate (Optional)")
        cert_form = QtWidgets.QFormLayout(cert_group)
        cert_form.setContentsMargins(10, 12, 10, 10)
        cert_form.setSpacing(8)
        cert_form.setFormAlignment(QtCore.Qt.AlignLeft | QtCore.Qt.AlignTop)

        self.use_cert_check = QtWidgets.QCheckBox("Use Certificate File")
        self.use_cert_check.setChecked(bool(self.settings.get("use_cert", False)))
        cert_form.addRow(self.use_cert_check)

        cert_row = QtWidgets.QHBoxLayout()
        self.cert_file_edit = QtWidgets.QLineEdit(self.settings.get("cert_file", "") or "")
        self.cert_file_edit.setPlaceholderText("Path to .pem / .crt certificate file")
        self.cert_file_edit.setEnabled(self.use_cert_check.isChecked())
        self.use_cert_check.toggled.connect(self.cert_file_edit.setEnabled)
        browse_btn = QtWidgets.QPushButton("Browse…")
        browse_btn.setEnabled(self.use_cert_check.isChecked())
        self.use_cert_check.toggled.connect(browse_btn.setEnabled)
        browse_btn.clicked.connect(self.browse_cert_file)
        cert_row.addWidget(self.cert_file_edit)
        cert_row.addWidget(browse_btn)
        cert_form.addRow("Certificate File:", cert_row)
        layout.addWidget(cert_group)
        return self._settings_scroll(widget)

    def browse_cert_file(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Select Certificate File",
            "",
            "Certificate Files (*.pem *.crt *.cer *.ca-bundle);;All Files (*)",
        )
        if path:
            self.cert_file_edit.setText(path)

    def _on_display_mode_changed(self, _index=None):
        self._sync_display_checks_for_mode()

    def _on_display_check_toggled(self, checked):
        mode = self.display_mode.currentData() or "single"
        sender = self.sender()
        if mode == "single" and checked:
            for cb in self._display_checks:
                if cb is not sender and cb.isChecked():
                    cb.blockSignals(True)
                    cb.setChecked(False)
                    cb.blockSignals(False)
        # Keep at least one display selected
        if not any(cb.isChecked() for cb in self._display_checks):
            fallback = sender if sender is not None else (
                self._display_checks[0] if self._display_checks else None
            )
            if fallback is not None:
                fallback.blockSignals(True)
                fallback.setChecked(True)
                fallback.blockSignals(False)

    def _sync_display_checks_for_mode(self):
        mode = self.display_mode.currentData() or "single"
        checked = [cb for cb in self._display_checks if cb.isChecked()]
        if mode == "single":
            keep = checked[0] if checked else (
                self._display_checks[0] if self._display_checks else None
            )
            for cb in self._display_checks:
                want = cb is keep
                if cb.isChecked() != want:
                    cb.blockSignals(True)
                    cb.setChecked(want)
                    cb.blockSignals(False)
        elif not checked and self._display_checks:
            self._display_checks[0].blockSignals(True)
            self._display_checks[0].setChecked(True)
            self._display_checks[0].blockSignals(False)

    def _selected_monitor_indexes(self):
        indexes = []
        for cb in getattr(self, "_display_checks", []):
            if cb.isChecked():
                indexes.append(int(cb.property("monitor_index")))
        if not indexes:
            indexes = [0]
        mode = self.display_mode.currentData() or "single"
        if mode == "single":
            indexes = [indexes[0]]
        return indexes

    def apply(self):
        s = self.settings
        s["speed"] = self.speed.value()
        s["update_interval"] = self.update_iv.value()
        s["ticker_height"] = self.ticker_height_spin.value()
        s["font"] = self.font_combo.currentText().strip() or "Ozone"
        s["docked"] = self.docked.isChecked()
        s["display_mode"] = self.display_mode.currentData() or "single"
        s["monitor_indexes"] = self._selected_monitor_indexes()
        s["monitor_index"] = s["monitor_indexes"][0]
        _normalize_display_settings(s)
        follow = []
        for i in range(self.follow_teams_list.count()):
            item = self.follow_teams_list.item(i)
            if item.checkState() == QtCore.Qt.Checked:
                follow.append(item.text())
        s["follow_teams"] = follow
        s["follow_team"] = follow[0] if follow else ""
        s["follow_alerts_only"] = self.follow_alerts_only.isChecked()
        s["follow_score_toasts"] = self.follow_score_toasts.isChecked()
        s["big_play_alerts"] = self.big_play_alerts.isChecked()
        s["play_td_music"] = self.play_td_music.isChecked()
        s["td_music_volume"] = int(self.td_volume.value())
        s["td_sound_files"] = {
            nick: path
            for nick, path in (self._td_sound_files or {}).items()
            if str(path or "").strip()
        }
        _normalize_sound_settings(s)
        s["standings_when_idle"] = self.standings_when_idle.isChecked()
        s["auto_hide_empty"] = self.auto_hide_empty.isChecked()
        _normalize_follow_settings(s)
        # Invert UI transparency % → stored alpha (0=clear, 255=opaque)
        s["background_opacity"] = int(
            round(255 * (100 - self.transparency.value()) / 100)
        )
        s["content_opacity"] = int(
            round(255 * (100 - self.content_transparency.value()) / 100)
        )
        mode = self.name_mode.currentData()
        s["show_team_cities"] = mode == "city"
        s["show_city_only"] = mode == "city_only"
        s["use_city_abbreviations"] = mode == "abbrev"
        s["show_last_play"] = self.show_lp.isChecked()
        s["show_drive_summary"] = self.show_drive.isChecked()
        s["show_qb_stats"] = self.show_qb.isChecked()
        s["show_ball_on"] = self.show_ball.isChecked()
        s["show_possession"] = self.show_poss.isChecked()
        s["glow_team_names"] = self.glow_names.isChecked()
        s["glow_all"] = self.glow_all.isChecked()
        s["include_final_games"] = self.finals.isChecked()
        s["include_postgame_stats"] = self.postgame.isChecked()
        s["postgame_font"] = (
            self.postgame_font_combo.currentText().strip() or "Gotham Black"
        )
        s["include_scheduled_games"] = self.scheduled.isChecked()
        s["live_games_only"] = self.live_only.isChecked()
        for prefix in ("weekly_leaders", "season_leaders"):
            s[f"{prefix}_mode"] = getattr(self, f"{prefix}_mode").currentData() or _LEADER_SHOW_OFF
            s[f"{prefix}_top_n"] = getattr(self, f"{prefix}_top_n").value()
            for cat in _LEADER_CATS:
                s[f"{prefix}_{cat}"] = getattr(self, f"{prefix}_{cat}").isChecked()
        _normalize_leaders_settings(s)
        s["use_proxy"] = self.use_proxy_check.isChecked()
        s["proxy"] = self.proxy_url_edit.text().strip()
        s["use_cert"] = self.use_cert_check.isChecked()
        s["cert_file"] = self.cert_file_edit.text().strip()

        # MLB pattern: store slot int for Secondary/Tertiary, hex for Custom;
        # omit Primary (default).
        team_colors = {}
        for team, widgets in self.color_buttons.items():
            slot_index = widgets["slot_combo"].currentIndex()
            if slot_index in (1, 2):
                team_colors[team] = slot_index
            elif slot_index == 3:
                hex_val = widgets["input"].text()
                if hex_val.startswith("#") and len(hex_val) == 7:
                    team_colors[team] = hex_val
        s["team_colors"] = team_colors
        return s


def _layout_tuple(settings, height, dpr):
    s = settings
    return (
        int(height),
        int(s.get("game_spacing_percent", 100)),
        int(s.get("font_scale_percent", 160)),
        int(s.get("player_font_scale_percent", 75)),
        s.get("font", "Ozone"),
        s.get("player_info_font", "Gotham Black"),
        bool(s.get("show_qb_stats", True)),
        bool(s.get("show_last_play", True)),
        bool(s.get("show_drive_summary", False)),
        bool(s.get("show_ball_on", True)),
        bool(s.get("show_possession", True)),
        bool(s.get("glow_team_names", False)),
        bool(s.get("glow_all", False)),
        bool(s.get("use_city_abbreviations", False)),
        bool(s.get("show_city_only", False)),
        bool(s.get("show_team_cities", False)),
        bool(s.get("include_postgame_stats", False)),
        s.get("postgame_font", "Gotham Black"),
        s.get("weekly_leaders_mode", _LEADER_SHOW_OFF),
        int(s.get("weekly_leaders_top_n", 3) or 3),
        bool(s.get("weekly_leaders_passing", True)),
        bool(s.get("weekly_leaders_rushing", True)),
        bool(s.get("weekly_leaders_receiving", True)),
        s.get("season_leaders_mode", _LEADER_SHOW_OFF),
        int(s.get("season_leaders_top_n", 3) or 3),
        bool(s.get("season_leaders_passing", True)),
        bool(s.get("season_leaders_rushing", True)),
        bool(s.get("season_leaders_receiving", True)),
        bool(s.get("standings_when_idle", True)),
        tuple(s.get("follow_teams") or []),
        round(float(dpr), 3),
    )


def _merged_card_cache(previous, current, active_ids):
    """Keep the new cards plus the other pregame rotation (day ↔ clock, spread ↔ O/U).

    Replacing the cache with only this fingerprint threw away that other image,
    so every 5s flip repainted five pregame cards and stalled the scroll.
    """
    merged = dict(current or {})
    for key, img in (previous or {}).items():
        if key in merged or img is None:
            continue
        if not isinstance(key, tuple) or not key:
            continue
        if key[0] == "post":
            gid = key[1] if len(key) > 1 else None
        elif key[0] in ("leaders", "standings"):
            continue
        else:
            gid = key[0]
            if len(key) < 2 or key[1] != "pre":
                continue
        if gid in active_ids:
            merged[key] = img
    return merged


def _slate_fp(
    settings,
    games,
    qb_index,
    height,
    dpr,
    league_leaders=None,
    standings=None,
    next_kickoff=None,
):
    layout = _layout_tuple(settings, height, dpr)
    jobs = _strip_card_jobs(
        games,
        qb_index,
        settings,
        league_leaders=league_leaders,
        standings=standings,
        next_kickoff=next_kickoff,
    )
    if not jobs:
        return ("empty", layout)
    return (
        tuple(job[0] for job in jobs),
        layout,
    )


def _poll_interval_ms(settings, games):
    """Live games use the settings interval. Idle slates poll slowly.

    A game within 10 minutes of kickoff keeps the fast interval so the
    switch to in-progress is not late.
    """
    base = max(5, int(settings.get("update_interval", 15)))
    games = games or []
    if any(g.get("state") == "in" for g in games):
        return base * 1000
    now = datetime.datetime.now().astimezone()
    for g in games:
        if g.get("state") != "pre":
            continue
        start = g.get("start") or ""
        try:
            kick = datetime.datetime.fromisoformat(str(start).replace("Z", "+00:00"))
            kick = kick.astimezone()
        except Exception:
            continue
        delta = (kick - now).total_seconds()
        if -120 <= delta <= _KICKOFF_SOON_SECONDS:
            return base * 1000
    return max(base, _IDLE_POLL_SECONDS) * 1000


def _compose_strip_image(card_images, settings, height, dpr):
    """Build the scrolling strip off the UI thread. Returns (QImage, period)."""
    if not card_images:
        return None, 0.0
    h = int(height)
    dpr = float(dpr)
    space_pct = max(0, min(200, int(settings.get("game_spacing_percent", 100))))
    space_scale = space_pct / 100.0
    inter_gap = max(29, int(round(h * 1.80 * space_scale)))
    widths = []
    for img in card_images:
        idpr = float(img.devicePixelRatio()) or dpr
        widths.append(max(1, int(round(img.width() / idpr))))
    n = len(widths)
    period = sum(widths) + n * inter_gap
    strip = QtGui.QImage(
        max(1, int(period * 2 * dpr)),
        max(1, int(h * dpr)),
        QtGui.QImage.Format_ARGB32_Premultiplied,
    )
    strip.setDevicePixelRatio(dpr)
    strip.fill(0)
    p = QtGui.QPainter(strip)
    x = 0.0
    for _ in range(2):
        for img, w in zip(card_images, widths):
            p.drawImage(QtCore.QRectF(x, 0, w, h), img)
            x += w + inter_gap
    p.end()
    return strip, float(period)


def _render_strip(host, games):
    """Paint every card and compose the strip (GUI thread; loading / empty only)."""
    cards = []
    if not games:
        img = _blank_image(int(320 * host.dpr), int(host.ticker_height * host.dpr))
        img.setDevicePixelRatio(host.dpr)
        p = QtGui.QPainter(img)
        p.setFont(host.main_font)
        p.setPen(QtGui.QColor("#FFD700"))
        p.drawText(20, host.ticker_height // 2 + 6, "NFL-TCKR — loading scores…")
        p.end()
        cards = [img]
    else:
        for _key, kind, game, side in _host_strip_jobs(host, games=games):
            try:
                if kind == "post":
                    cards.append(build_postgame_stats_card(host, game, side))
                elif kind in ("leaders", "standings"):
                    cards.append(
                        build_standings_card(host, game)
                        if kind == "standings"
                        else build_league_leaders_card(host, game)
                    )
                else:
                    cards.append(build_game_card(host, game, host.qb_rotate_index))
            except Exception as e:
                label = (
                    game.get("title")
                    if kind in ("leaders", "standings")
                    else game.get("game_id")
                )
                print(f"[CARD] {label}: {e}")
    return _compose_strip_image(cards, host.settings, host.ticker_height, host.dpr)


class _SlateThread(QtCore.QThread):
    """Network fetch only. Card pixels are painted by _CardPaintThread."""

    result_ready = QtCore.pyqtSignal(object)

    def __init__(self, fn):
        super().__init__()
        self._fn = fn

    def run(self):
        payload = self._fn()
        if payload is not None:
            self.result_ready.emit(payload)


class _FontHost:
    """Font/settings snapshot so a card can be painted off the GUI thread."""

    _FONT_ATTRS = (
        "main_font", "score_font", "small_font", "small_font_bold",
        "small_font_regular", "tiny_font", "vs_font", "time_font",
        "situation_font", "play_font", "linescore_font", "postgame_font",
    )

    def __init__(self, ticker):
        self.settings = dict(_host_settings(ticker))
        self.ticker_height = int(ticker.ticker_height)
        self.dpr = float(ticker.dpr)
        self.qb_rotate_index = int(ticker.qb_rotate_index)
        self.qb_faux_bold = bool(getattr(ticker, "qb_faux_bold", False))
        self._logged_card_align = True
        for name in self._FONT_ATTRS:
            src = getattr(ticker, name, None)
            if src is None:
                continue
            font = QtGui.QFont(src)
            px = font.pixelSize()
            if px > 0:
                font.setPixelSize(px)
            setattr(self, name, font)


def _rebind_fonts_for_thread(host):
    """QFont objects are created on this thread before any QPainter uses them."""
    for name in _FontHost._FONT_ATTRS:
        src = getattr(host, name, None)
        if src is None:
            continue
        font = QtGui.QFont(src.family())
        px = src.pixelSize()
        if px > 0:
            font.setPixelSize(px)
        elif src.pointSize() > 0:
            font.setPointSize(src.pointSize())
        font.setWeight(src.weight())
        font.setBold(src.bold())
        font.setItalic(src.italic())
        font.setStyleStrategy(src.styleStrategy())
        setattr(host, name, font)


def _host_for_paint_thread(host):
    clone = _FontHost.__new__(_FontHost)
    clone.__dict__.update(host.__dict__)
    clone.settings = dict(host.settings)
    _rebind_fonts_for_thread(clone)
    return clone


def _render_strip_card(host, kind, game, side, base):
    """Paint one strip card onto QImages. Safe off the GUI thread."""
    new_base = None
    img = None
    if kind == "post":
        img = build_postgame_stats_card(host, game, side)
    elif kind == "leaders":
        img = build_league_leaders_card(host, game)
    elif kind == "standings":
        img = build_standings_card(host, game)
    elif (
        game.get("state") in ("in", "post")
        and not bool(host.settings.get("glow_all"))
    ):
        if base is None or base.isNull():
            base = build_game_card(
                host, game, host.qb_rotate_index, layer="base",
            )
            if base is not None and not base.isNull():
                new_base = base
        if base is not None and not base.isNull():
            img = stamp_live_card(base, host, game, host.qb_rotate_index)
        else:
            img = build_game_card(host, game, host.qb_rotate_index)
    else:
        img = build_game_card(host, game, host.qb_rotate_index)
    return img, new_base


class _CardPaintThread(QtCore.QThread):
    """Paint one card onto a QImage. QPainter on QImage is allowed off the GUI thread."""

    result_ready = QtCore.pyqtSignal(object)

    def __init__(self, job):
        super().__init__()
        self._job = job

    def run(self):
        job = self._job
        time.sleep(0)
        t0 = time.perf_counter()
        img = None
        new_base = None
        error = None
        try:
            host = _host_for_paint_thread(job["host"])
            img, new_base = _render_strip_card(
                host, job["kind"], job["game"], job["side"], job.get("base"),
            )
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        self.result_ready.emit({
            "gen": job["gen"],
            "key": job["key"],
            "kind": job["kind"],
            "game": job["game"],
            "side": job["side"],
            "bkey": job.get("bkey"),
            "img": img,
            "new_base": new_base,
            "error": error,
            "ms": (time.perf_counter() - t0) * 1000.0,
        })


# ---------------------------------------------------------------------------
# Mirror bar (extra monitors — paints from the primary NFLTicker)
# ---------------------------------------------------------------------------
class TickerMirror(QtWidgets.QWidget):
    """Lightweight per-monitor bar that mirrors the primary ticker strip."""

    def __init__(self, owner, screen, span_origin_x=0.0):
        super().__init__()
        self.owner = owner
        self.settings = owner.settings
        self._screen = screen
        self._target_screen = screen
        self.span_origin_x = float(span_origin_x)
        self.dpr = float(screen.devicePixelRatio()) if screen else 1.0
        self.ticker_height = int(owner.settings.get("ticker_height", 72))
        self.cached_background = None
        self._cached_bg_key = None

        # AppBar state (methods borrowed from NFLTicker after class body)
        self._appbar_registered = False
        self._appbar_passive_dock = False
        self._appbar_reserved_phys = None
        self._appbar_hmonitor = None
        self._appbar_on_primary = True
        self._appbar_stack_top_phys = 0
        self._sister_gone_streak = 0
        self._dock_clear_streak = 0
        self._force_shell_appbar = False
        self._appbar_init_done = False
        self._parking_appbar_window = False
        self._ticker_hidden_for_fullscreen = False
        self._fullscreen_override_exes = owner._fullscreen_override_exes
        self._workarea_broadcast_gen = 0

        self.setWindowFlags(
            QtCore.Qt.FramelessWindowHint
            | QtCore.Qt.WindowStaysOnTopHint
            | QtCore.Qt.Tool
        )
        self.setAttribute(QtCore.Qt.WA_TranslucentBackground)
        self.setAttribute(QtCore.Qt.WA_NoSystemBackground, True)
        self.setMouseTracking(True)
        self.setFocusPolicy(QtCore.Qt.StrongFocus)
        self.setWindowTitle("NFL-TCKR")
        self.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(
            lambda pos: owner._context_menu(self.mapToGlobal(pos))
        )

        geo = screen.geometry()
        self.setGeometry(geo.x(), geo.y(), geo.width(), self.ticker_height)

        self._fullscreen_timer = QtCore.QTimer(self)
        self._fullscreen_timer.timeout.connect(self._check_fullscreen)
        self._fullscreen_timer.setInterval(2000)

    def effective_scroll_offset(self):
        """Scroll offset for this viewport (clone = same; span = +prior widths)."""
        base = float(self.owner.scroll_offset)
        mode = self.owner.settings.get("display_mode", "single")
        if mode == "span":
            return base + self.span_origin_x
        return base

    def rebind_screen(self, screen, span_origin_x, height):
        self._screen = screen
        self._target_screen = screen
        self.span_origin_x = float(span_origin_x)
        self.dpr = float(screen.devicePixelRatio()) if screen else 1.0
        self.ticker_height = int(height)
        self.cached_background = None
        self._cached_bg_key = None
        geo = screen.geometry()
        self.setGeometry(geo.x(), geo.y(), geo.width(), self.ticker_height)

    def showEvent(self, event):
        super().showEvent(event)
        if not getattr(self, "_appbar_init_done", False):
            self._appbar_init_done = True
            if self.settings.get("docked", True):
                QtCore.QTimer.singleShot(100, self.setup_appbar)
                QtCore.QTimer.singleShot(500, self._ensure_appbar_registered)
                QtCore.QTimer.singleShot(700, self._sync_appbar_below_top_docks)
                QtCore.QTimer.singleShot(1800, self._sync_appbar_below_top_docks)
            if not self._fullscreen_timer.isActive():
                self._fullscreen_timer.start()

    def closeEvent(self, event):
        if hasattr(self, "_fullscreen_timer"):
            self._fullscreen_timer.stop()
        self.remove_appbar()
        event.accept()

    def enterEvent(self, event):
        self.owner._on_bar_enter(self)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.owner._on_bar_leave(self)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        self.owner._on_bar_click(self, event)
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        self.owner.keyPressEvent(event)
        event.accept()

    def nativeEvent(self, eventType, message):
        """Handle AppBar notifications on this mirror's HWND."""
        if sys.platform == "win32":
            et = eventType
            if isinstance(et, bytes):
                et = et.decode("ascii", errors="ignore")
            if et == "windows_generic_MSG":
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_APPBAR and msg.wParam == ABN_POSCHANGED:
                    if getattr(self, "_appbar_registered", False) and not getattr(
                        self, "_appbar_passive_dock", False
                    ):
                        QtCore.QTimer.singleShot(
                            0,
                            lambda: self._refresh_appbar_geometry(
                                notify_work_area=False, reason="ABN_POSCHANGED"
                            ),
                        )
                    return True, 0
        return QtWidgets.QWidget.nativeEvent(self, eventType, message)

    def moveEvent(self, event):
        QtWidgets.QWidget.moveEvent(self, event)
        if getattr(self, "_parking_appbar_window", False):
            return
        if not self.settings.get("docked", True):
            return
        if getattr(self, "_appbar_reserved_phys", None):
            self._park_window_at_reserved()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        w, h = self.width(), self.height()
        owner = self.owner

        # Rolled-up hit strip must stay fully invisible (no bg / content bleed).
        if getattr(owner, "_rolled_up", False):
            painter.setCompositionMode(QtGui.QPainter.CompositionMode_Source)
            painter.fillRect(self.rect(), QtCore.Qt.transparent)
            painter.end()
            return

        if owner._current_alert is not None:
            now = owner._elapsed.nsecsElapsed() / 1_000_000.0
            phase_elapsed = now - owner._alert_phase_start
            owner._render_scoring_alert(
                painter,
                owner._alert_phase,
                phase_elapsed,
                w=w,
                h=h,
                dpr=self.dpr,
            )
            painter.end()
            return

        opacity = int(owner.settings.get("background_opacity", 230))
        led = bool(owner.settings.get("led_background", True))
        bg_key = (led, opacity, w, h, VERSION)
        if self._cached_bg_key != bg_key or self.cached_background is None:
            self.cached_background = QtGui.QPixmap(w, h)
            self.cached_background.fill(QtCore.Qt.transparent)
            bg = QtGui.QPainter(self.cached_background)
            bg.fillRect(0, 0, w, h, QtGui.QColor(0, 0, 0, opacity))
            if led:
                bg.setPen(QtGui.QColor(20, 40, 20, 80))
                for y in range(0, h, 3):
                    bg.drawLine(0, y, w, y)
            bg.setPen(QtGui.QColor(80, 80, 80, 120))
            bg.setFont(owner.tiny_font)
            bg.drawText(6, h - 4, f"NFL-TCKR {VERSION}")
            bg.end()
            self._cached_bg_key = bg_key
        painter.drawPixmap(0, 0, self.cached_background)

        if owner._intro_hold:
            owner._draw_intro_title(painter, w, h)
            painter.end()
            return

        if owner._scroll_entries and owner._strip_w > 0:
            content_alpha = (
                max(0, min(255, int(owner.settings.get("content_opacity", 255)))) / 255.0
            )
            painter.setOpacity(content_alpha)
            _smooth = self.dpr < 2.0
            if _smooth:
                painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, True)
            offset = self.effective_scroll_offset()
            period = owner._strip_w
            gap = owner._card_gap
            view_w = w
            pulse_a = _red_zone_pulse_alpha()
            metas = owner._scroll_entry_meta
            for lap in (0.0, period):
                x = lap - offset
                for i, (img, cw) in enumerate(owner._scroll_entries):
                    if x + cw > 0 and x < view_w:
                        painter.drawImage(QtCore.QRectF(x, 0, cw, h), img)
                        side = _scroll_pulse_side(metas, i)
                        if side:
                            painter.save()
                            painter.setOpacity(content_alpha * pulse_a)
                            _stamp_rz_pulse(painter, img, x, 0, cw, h)
                            painter.restore()
                    x += cw + gap
                    if x >= view_w:
                        break
            if _smooth:
                painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, False)
            painter.setOpacity(1.0)

        painter.end()


# ---------------------------------------------------------------------------
# Ticker window
# ---------------------------------------------------------------------------
class NFLTicker(QtWidgets.QWidget):
    games_ready = QtCore.pyqtSignal(list)
    fetch_failed = QtCore.pyqtSignal(str)
    slate_ready = QtCore.pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.settings = get_settings()
        _normalize_display_settings(self.settings)
        _normalize_leaders_settings(self.settings)
        _normalize_follow_settings(self.settings)
        self.games = []
        self._league_leaders = _empty_league_leaders()
        self._standings = _empty_standings()
        self._next_kickoff = None
        self._follow_cycle_index = 0
        self._rolled_up = False
        self._suppress_auto_hide = False
        self._manual_hide = False  # H key roll-up; clears on H/hover restore
        # None = use settings; True/False = session-only G toggle for post-game stats
        self._session_show_postgame = None
        self._full_ticker_height = int(self.settings.get("ticker_height", 64))
        self._roll_hover_timer = QtCore.QTimer(self)
        self._roll_hover_timer.setSingleShot(True)
        self._roll_hover_timer.timeout.connect(self._on_roll_hover_elapsed)
        self.card_images = []
        self.scroll_offset = 0.0  # float for sub-pixel scroll (MLB pattern)
        self._intro_hold = not _cli_faststart
        self._scroll_primed = False  # first loop enters from the right
        self.paused = False
        self._key_paused = False  # P / Space latch; hover does not clear it
        self._follow_hold = False  # F centered the follow-team game
        self._scroll_entry_teams = []
        self._scroll_entry_meta = []
        self.qb_rotate_index = 0
        self._fetching = False
        self._worker_busy = False
        self._worker_pending = False
        self._pending_fetch = False
        self._job_gen = 0
        self._slate_threads = []
        self._card_threads = []
        self._card_paint_busy = False
        self._scroll_entries = []  # (QImage, logical width) drawn per frame
        self._loop_marker = None
        self._loop_marker_key = None
        self._card_gap = 0
        self._strip_w = 0.0
        self._build_gen = 0
        self._build_fp = None
        self._build_i = 0
        self._build_jobs = []
        self._build_order = []
        self._build_cards = []  # prior strip images by order index (partial swap)
        self._build_cache = {}
        self._build_host = None
        self._scroll_speed_px_per_ms = 0.0
        self._scroll_step_px = 0.0  # fixed px per timer tick (stable dx)
        self._last_frame_ms = 0.0
        self._slate_fp = None  # last composed visual fingerprint
        self._card_cache = {}
        self._card_base_cache = {}
        self._card_cache_layout = None
        self.cached_background = None
        self._cached_bg_key = None
        self._mirrors = []
        self._span_origin_x = 0.0  # primary offset into virtual span (usually 0)

        # AppBar / desktop reservation (MLB-TCKR path)
        self._appbar_registered = False
        self._appbar_passive_dock = False
        self._appbar_reserved_phys = None
        self._appbar_hmonitor = None
        self._appbar_on_primary = True
        self._appbar_stack_top_phys = 0
        self._sister_gone_streak = 0
        self._dock_clear_streak = 0
        self._force_shell_appbar = False
        self._appbar_init_done = False
        self._parking_appbar_window = False
        self._ticker_hidden_for_fullscreen = False
        self._fullscreen_override_exes = {
            x.lower() for x in self.settings.get("fullscreen_override_exes", [])
        }

        # Scoring-play flash (MLB-style sweep overlay)
        self._alert_queue = []
        self._current_alert = None
        self._last_scoring_alert = None
        self._alert_phase = "idle"  # idle | in | hold | out
        self._alert_phase_start = 0.0
        self._alert_layers = {}  # (w, h, dpr) -> pre-rasterized banner layers
        self._strip_publish_deferred = False  # slate rebuild waiting on alert
        self._card_build_deferred = False  # card paint queue waiting on alert
        self._last_alert_hitch_t = 0.0
        self._seen_scoring_ids = set()  # "gameId:playId" already observed
        self._seen_big_play_ids = set()  # same key; one banner per play
        self._seeded_games = set()  # game_ids whose existing plays were seeded (no flash)
        self._seen_drive_ids = {}  # game_id -> set of play ids already surfaced
        self._play_steps = {}  # game_id -> [play, ...] still to show
        self._play_snap = {}  # game_id -> scoreboard situation after the queue
        self._play_shown = {}  # game_id -> fields currently on the card
        self._board_clock = {}  # game_id -> last raw scoreboard clock string
        # Play-snap clock kept only while the scoreboard is stuck behind a new play.
        self._play_clock_override = {}  # game_id -> play clock detail
        self._elapsed = QtCore.QElapsedTimer()
        self._elapsed.start()
        self._alert_timer = QtCore.QTimer(self)
        self._alert_timer.setTimerType(QtCore.Qt.PreciseTimer)
        self._alert_timer.timeout.connect(self._tick_alert)

        # TD song clips: one file per team under audio/td/ (8s, fade 7–8s)
        self._td_player = None
        self._td_using_mci = False
        self._td_mci_open = False
        self._td_fade_timer = QtCore.QTimer(self)
        self._td_fade_timer.setInterval(50)
        self._td_fade_timer.timeout.connect(self._tick_td_music_fade)
        self._td_fade_started = False
        self._td_play_started_ms = 0.0
        self._td_volume_pct = 100
        self._td_previewing = False
        self._td_test_index = 0  # next team for A key TD music test
        self._td_test_last_ms = 0.0  # debounce duplicate A key events
        self._td_play_gen = 0

        self.setWindowFlags(
            QtCore.Qt.FramelessWindowHint
            | QtCore.Qt.WindowStaysOnTopHint
            | QtCore.Qt.Tool
        )
        self.setAttribute(QtCore.Qt.WA_TranslucentBackground)
        self.setAttribute(QtCore.Qt.WA_NoSystemBackground, True)
        self.setMouseTracking(True)
        self.setFocusPolicy(QtCore.Qt.StrongFocus)
        self.setWindowTitle("NFL-TCKR")
        self.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(
            lambda pos: self._context_menu(self.mapToGlobal(pos))
        )

        self.ticker_height = int(self.settings.get("ticker_height", 72))
        plan = resolve_display_plan(self.settings, prefer_saved_screen=True)
        if plan:
            self._screen = plan[0][0]
        else:
            self._screen = QtWidgets.QApplication.primaryScreen()
        self._target_screen = self._screen  # alias used by AppBar helpers
        self.dpr = float(self._screen.devicePixelRatio()) if self._screen else 1.0
        if self._screen is not None:
            geo = self._screen.geometry()
            self.setGeometry(geo.x(), geo.y(), geo.width(), self.ticker_height)

        self._fullscreen_timer = QtCore.QTimer(self)
        self._fullscreen_timer.timeout.connect(self._check_fullscreen)
        self._fullscreen_timer.setInterval(2000)

        self._init_fonts()
        self._build_tray()

        self.games_ready.connect(self._on_games, QtCore.Qt.QueuedConnection)
        self.slate_ready.connect(self._on_slate, QtCore.Qt.QueuedConnection)
        self.fetch_failed.connect(
            lambda m: print(f"[ESPN] {m}"), QtCore.Qt.QueuedConnection
        )

        # Animation clock: prefer DwmFlush VBlank (MLB). QTimer is fallback only —
        # residual "little judder" with fixed dx was phase drift vs the display.
        _hz = self._screen.refreshRate() if self._screen else 60.0
        if _hz < 20.0:
            _hz = 60.0
        self._display_hz = _hz
        self._vblank_period_ms = 1000.0 / _hz
        # QTimer fallback uses a short interval; VBlank path uses period for step.
        self._scroll_timer_interval_ms = min(8, max(4, round(1000.0 / _hz)))
        self._update_scroll_speed()
        print(
            f"[TICKER] Display refresh: {_hz:.0f} Hz → "
            f"VBlank step {self._vblank_period_ms:.3f} ms, "
            f"QTimer fallback {self._scroll_timer_interval_ms} ms "
            f"(step {self._scroll_step_px:.3f} px/refresh, "
            f"{self._scroll_speed_px_per_ms:.4f} px/ms)"
        )

        self.scroll_timer = QtCore.QTimer(self)
        self.scroll_timer.timeout.connect(lambda: self._tick_scroll(_vsync=False))
        self.scroll_timer.setTimerType(QtCore.Qt.PreciseTimer)

        self._vblank_scroll_pending = False
        self._vblank_drops = 0
        self._vblank_posted_mono = 0.0
        self._vblank_queue_ms = 0.0
        self._gui_work_log = []
        self._vblank_fail_reason = ""
        self._vblank_driver = _VBlankDriver(notify_target=self)
        self._vblank_driver.start()
        # Keep QTimer stopped while VBlank owns the clock (started on fail).

        # Scroll judder window (NFL_TCKR_SCROLL_DEBUG=1) — mirrors MLB _judder_profile_frame
        self._scroll_dbg_win_t0 = time.monotonic()
        self._scroll_dbg_tick_dts = []
        self._scroll_dbg_paint_dts = []
        self._scroll_dbg_paint_costs = []
        self._scroll_dbg_deltas_px = []
        self._scroll_dbg_spikes = 0
        self._scroll_dbg_n_ticks = 0
        self._scroll_dbg_n_paints = 0
        self._scroll_dbg_n_paused = 0
        self._scroll_dbg_last_paint_ms = 0.0
        if _NFL_SCROLL_DEBUG:
            _scroll_dbg(
                "profiler enabled — "
                f"VBlank {self._vblank_period_ms:.2f}ms "
                f"fixed-step={self._scroll_step_px:.3f}px "
                f"display={self._display_hz:.0f}Hz "
                f"speed={self._scroll_speed_px_per_ms:.4f}px/ms "
                f"(summary ~1s; SPIKE when tick dt > 1.5× VBlank; "
                f"off: omit --debug / SCROLL_DEBUG=False / NFL_TCKR_SCROLL_DEBUG=0)"
            )
        print(
            "[TICKER] hitch log on — a gap longer than 2 refreshes prints "
            "[HITCH] with the GUI work that ran during it "
            "(card build, paint, appbar, fullscreen check)",
            flush=True,
        )

        self.update_timer = QtCore.QTimer(self)
        self.update_timer.timeout.connect(self.refresh_games)
        if not _cli_test:
            self.update_timer.start(int(self.settings.get("update_interval", 15)) * 1000)

        # Walk drive plays that arrived between polls. Shorter than the poll.
        self._play_timer = QtCore.QTimer(self)
        self._play_timer.setInterval(800)
        self._play_timer.timeout.connect(self._tick_play_steps)

        self.qb_timer = QtCore.QTimer(self)
        self.qb_timer.timeout.connect(self._rotate_qb)
        self.qb_timer.start(QB_ROTATE_MS)

        if self._intro_hold:
            self._intro_timer = QtCore.QTimer(self)
            self._intro_timer.setSingleShot(True)
            self._intro_timer.timeout.connect(self._end_intro)
            self._intro_timer.start(INTRO_HOLD_MS)
            print(f"[NFL-TCKR] title hold {INTRO_HOLD_MS}ms (skip with --faststart)")
        else:
            print("[NFL-TCKR] --faststart: skipping title hold")

        if _cli_test:
            self._test_tick = 0
            self.games = build_test_games()
            self._detect_scoring_alerts(self.games)
            self._publish_strip()
            print(f"[NFL-TCKR] {len(self.games)} test game(s) loaded")
            self._test_timer = QtCore.QTimer(self)
            self._test_timer.timeout.connect(self._advance_test_slate)
            self._test_timer.start(TEST_ADVANCE_MS)
        else:
            self.refresh_games()

        # Extra monitors after fonts/tray exist (mirrors paint with owner fonts).
        self._apply_display_plan(show_mirrors=False, prefer_saved_screen=True)

    def _destroy_mirrors(self):
        for mirror in list(getattr(self, "_mirrors", []) or []):
            try:
                mirror.hide()
                mirror.remove_appbar()
                mirror.close()
                mirror.deleteLater()
            except Exception:
                pass
        self._mirrors = []

    def _maybe_persist_dock_screen(self, screen, monitor_index=None, prefer_saved_screen=False):
        """Save the bar's monitor. Do not replace a missing saved screen with a fallback."""
        if not isinstance(self, NFLTicker) or screen is None:
            return
        had = _dock_screen_was_saved(self.settings)
        saved = _find_saved_dock_screen(self.settings)
        if prefer_saved_screen and had and saved is None:
            return
        if prefer_saved_screen and saved is not None and screen is not saved:
            return
        name = (screen.name() or "").strip()
        geo = _screen_geometry_dict(screen)
        changed = False
        if str(self.settings.get("dock_screen_name") or "") != name:
            self.settings["dock_screen_name"] = name
            changed = True
        if self.settings.get("dock_screen_geometry") != geo:
            self.settings["dock_screen_geometry"] = geo
            changed = True
        if (
            monitor_index is not None
            and str(self.settings.get("display_mode") or "single") == "single"
        ):
            try:
                current = int(self.settings.get("monitor_index", 0))
            except (TypeError, ValueError):
                current = -1
            if current != int(monitor_index):
                self.settings["monitor_indexes"] = [int(monitor_index)]
                self.settings["monitor_index"] = int(monitor_index)
                changed = True
        if changed:
            save_settings(self.settings)
            print(
                f"[TICKER] Dock screen saved: {name or '(unnamed)'} "
                f"{geo['width']}x{geo['height']} @ {geo['x']},{geo['y']}"
            )

    def _apply_display_plan(self, show_mirrors=True, prefer_saved_screen=False):
        """Place primary + mirrors from display_mode / monitor_indexes.

        prefer_saved_screen is for startup: dock on the saved monitor when it
        is still connected. Settings Apply passes False so the checkbox wins,
        then the chosen screen is saved.
        """
        _normalize_display_settings(self.settings)
        plan = resolve_display_plan(
            self.settings, prefer_saved_screen=prefer_saved_screen
        )
        self._full_ticker_height = int(self.settings.get("ticker_height", 72))
        # Paint height stays full; window height may be the 2px roll-up hit strip.
        self.ticker_height = self._full_ticker_height
        win_h = self._visible_bar_height()

        # Tear down existing AppBars before moving windows.
        self.remove_appbar()
        self._destroy_mirrors()

        if not plan:
            self._appbar_init_done = False
            return

        # Cumulative widths for span continuity (left → right).
        origins = []
        running = 0.0
        for screen, _idx, _is_primary in plan:
            origins.append(running)
            running += float(screen.geometry().width())

        primary_screen, primary_idx, _ = plan[0]
        self._screen = primary_screen
        self._target_screen = primary_screen
        self.dpr = float(primary_screen.devicePixelRatio())
        self._span_origin_x = origins[0]
        geo = primary_screen.geometry()
        self.setGeometry(geo.x(), geo.y(), geo.width(), win_h)

        mode = self.settings.get("display_mode", "single")
        for i, (screen, idx, is_primary) in enumerate(plan):
            if is_primary:
                continue
            mirror = TickerMirror(self, screen, span_origin_x=origins[i])
            mirror.ticker_height = self.ticker_height
            mirror._fullscreen_override_exes = self._fullscreen_override_exes
            mgeo = screen.geometry()
            mirror.setGeometry(mgeo.x(), mgeo.y(), mgeo.width(), win_h)
            self._mirrors.append(mirror)
            if show_mirrors:
                mirror.show()

        labels = ", ".join(
            f"{idx}@{screen.geometry().width()}px" for screen, idx, _ in plan
        )
        print(
            f"[TICKER] Display plan mode={mode} primary={primary_idx} "
            f"monitors=[{labels}] mirrors={len(self._mirrors)}"
        )
        self._maybe_persist_dock_screen(
            primary_screen, primary_idx, prefer_saved_screen
        )

        # If already visible (settings Apply), re-dock here. First show still
        # goes through showEvent so leave _appbar_init_done False until then.
        if self.isVisible():
            self._appbar_init_done = True
            if self.settings.get("docked", True):
                QtCore.QTimer.singleShot(100, self.setup_appbar)
                QtCore.QTimer.singleShot(500, self._ensure_appbar_registered)
                QtCore.QTimer.singleShot(700, self._sync_appbar_below_top_docks)
            for mirror in self._mirrors:
                # Fresh mirrors run their own showEvent AppBar path.
                if mirror.isVisible() and getattr(mirror, "_appbar_init_done", False):
                    if self.settings.get("docked", True):
                        QtCore.QTimer.singleShot(100, mirror.setup_appbar)
                        QtCore.QTimer.singleShot(500, mirror._ensure_appbar_registered)
        else:
            self._appbar_init_done = False

    def _repaint_mirrors(self, vsync=False):
        t0 = time.perf_counter()
        n = 0
        for mirror in getattr(self, "_mirrors", []) or []:
            if not mirror.isVisible():
                continue
            n += 1
            if vsync:
                mirror.repaint()
            else:
                mirror.update()
        if n:
            self._note_gui_work(f"mirrors×{n}", t0, min_ms=3.0)

    def _show_mirrors(self):
        for mirror in getattr(self, "_mirrors", []) or []:
            if not mirror.isVisible():
                mirror.show()

    def _init_fonts(self):
        scale = self.settings.get("font_scale_percent", 160) / 100.0
        # MLB-TCKR formula for pitcher/batter / player-info text
        pscale = self.settings.get("player_font_scale_percent", 75) / 100.0
        ticker_request = _ticker_font_request(self.settings)
        player_request = self.settings.get("player_info_font", "Gotham Black") or "Gotham Black"
        family = resolve_font_family(ticker_request, "Arial Black")
        player_family = resolve_font_family(player_request, family)
        ticker_source = font_resolve_source(ticker_request, "Arial Black")
        player_source = font_resolve_source(player_request, family)
        h = self.ticker_height

        self.main_font = QtGui.QFont(family)
        self.main_font.setPixelSize(max(12, int(h * 0.38 * scale)))
        self.main_font.setBold(True)

        # Scores sit beside the names; a bit larger than the team-name face.
        self.score_font = QtGui.QFont(family)
        self.score_font.setPixelSize(max(14, int(h * 0.45 * scale)))
        self.score_font.setBold(True)

        # QB / player stats — the selected player-info face, not a substituted sans.
        # Labels are the same face, 1px smaller.
        base_small_px = max(6, int(h * 0.22 * scale * 0.5)) + 3
        small_px = max(6, int(base_small_px * pscale))
        label_px = max(5, small_px - 1)
        self.small_font = QtGui.QFont(player_family)
        self.small_font.setPixelSize(small_px)
        self.small_font_bold = QtGui.QFont(self.small_font)
        self.small_font_regular = QtGui.QFont(self.small_font)
        self.small_font_regular.setPixelSize(label_px)
        self.qb_faux_bold = False

        # Down uses Ozone (ticker LED face, same as team names / scores /
        # quarter table); last play uses fonts/PixelFont7-G02A.ttf (Pixel
        # Font7, ~7px em). Integer size stays in the 8–14 band so glyphs
        # stay crisp on a ~72px bar; unscaled by font_scale_percent so
        # clock + down + up to three play lines fit. Down text is uppercased when
        # drawn (Ozone has no readable lowercase).
        situation_px = max(10, int(h * 0.20))
        # ~10px at h=72; clamp to 8–14 so the pixel face is not smeared.
        play_px = max(8, min(14, int(h * 0.14)))
        if play_px >= situation_px:
            play_px = max(8, situation_px - 2)
        self.situation_font = QtGui.QFont(family)
        self.situation_font.setPixelSize(situation_px)
        play_family, play_source = _load_bundled_font_file("PixelFont7-G02A.ttf")
        if not play_family:
            play_family = resolve_font_family("Pixel Font7", player_family)
            play_source = font_resolve_source("Pixel Font7", player_family)
        self.play_font = QtGui.QFont(play_family)
        self.play_font.setPixelSize(play_px)

        # Quarter / linescore grid: same LED face as team names and scores
        # (Ozone). Heading (FINAL / HALFTIME) stays on time_font.
        linescore_px = max(8, int(h * 0.125))
        self.linescore_font = QtGui.QFont(family)
        self.linescore_font.setPixelSize(linescore_px)

        post_request = _postgame_font_request(self.settings)
        post_family = resolve_font_family(post_request, player_family)
        post_source = font_resolve_source(post_request, player_family)
        self.postgame_font = QtGui.QFont(post_family)
        self.postgame_font.setPixelSize(max(2, situation_px * 2))

        self.tiny_font = QtGui.QFont(family)
        self.tiny_font.setPixelSize(max(7, int(h * 0.15 * scale * pscale)))

        self.vs_font = QtGui.QFont(family)
        self.vs_font.setPixelSize(max(10, int(h * 0.28 * scale)))
        self.vs_font.setBold(True)

        # Kickoff / quarter-clock — visibly smaller than vs_font / prior center text
        self.time_font = QtGui.QFont(family)
        self.time_font.setPixelSize(max(6, int(h * 0.16 * scale)) + 1)
        self.time_font.setBold(True)

        _dbg(f"font ticker request '{ticker_request}' -> {family} ({ticker_source})")
        _dbg(
            f"font player info request '{player_request}' -> "
            f"{player_family} ({player_source})"
        )
        _dbg(
            f"font last play request 'PixelFont7-G02A.ttf' -> "
            f"{play_family} ({play_source})"
        )
        _dbg(
            f"font post-game stats request '{post_request}' -> "
            f"{post_family} ({post_source})"
        )
        for label, font in (
            ("team names", self.main_font),
            ("scores", self.score_font),
            ("clock / kickoff / break heading", self.time_font),
            ("pregame vs / final mark", self.vs_font),
            ("qb name and numbers", self.small_font_bold),
            ("qb labels (YDS TD INT)", self.small_font_regular),
            ("down and distance", self.situation_font),
            ("last play", self.play_font),
            ("quarter table", self.linescore_font),
            ("post-game stats", self.postgame_font),
            ("center sub line", self.small_font),
            ("version watermark", self.tiny_font),
        ):
            _dbg(f"font {label}: {_font_debug_desc(font)}")
        _dbg(
            f"font quarter table: {_font_debug_desc(self.linescore_font)} "
            f"(sized down to fit the bar); heading uses time_font"
        )
        _dbg(f"font scoring alert: {family} (ticker face, sized to the bar)")

    def _populate_app_menu(self, menu):
        """Same actions for tray click and ticker right-click."""
        menu.addAction("Settings…", self.open_settings)
        menu.addAction("Refresh", self.refresh_games)
        menu.addAction("Pause / Resume", self.toggle_pause)
        menu.addSeparator()
        menu.addAction("About…", self.show_about)
        menu.addSeparator()
        menu.addAction("Quit", QtWidgets.QApplication.quit)

    def _build_tray(self):
        # Branded NFL-TCKR-icon for window + tray (jpg preferred — see load_app_icon).
        if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            print("[NFL-TCKR] system tray not available — skipping tray icon")
            return
        app_icon = load_app_icon()
        if app_icon.isNull() or not app_icon.availableSizes():
            print("[NFL-TCKR] app icon missing/empty — using style fallback for tray")
            app_icon = self.style().standardIcon(QtWidgets.QStyle.SP_ComputerIcon)
        self.setWindowIcon(app_icon)
        self.tray = QtWidgets.QSystemTrayIcon(app_icon, self)
        self.tray.setIcon(app_icon)
        self.tray.setToolTip(f"NFL-TCKR {VERSION}")
        self._tray_menu = QtWidgets.QMenu()
        self._populate_app_menu(self._tray_menu)
        # Right-click uses this; left-click handled in _on_tray_activated.
        self.tray.setContextMenu(self._tray_menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()
        print(
            f"[NFL-TCKR] tray icon visible={self.tray.isVisible()} "
            f"sizes={list(app_icon.availableSizes())}",
            flush=True,
        )

    def _on_tray_activated(self, reason):
        """Left-click (and double-click) opens the same menu as ticker right-click."""
        if reason in (
            QtWidgets.QSystemTrayIcon.Trigger,
            QtWidgets.QSystemTrayIcon.DoubleClick,
        ):
            menu = getattr(self, "_tray_menu", None)
            if menu is not None:
                menu.popup(QtGui.QCursor.pos())

    def _context_menu(self, global_pos):
        menu = QtWidgets.QMenu(self)
        self._populate_app_menu(menu)
        menu.exec_(global_pos)

    def show_about(self):
        AboutDialog(self).exec_()

    def open_settings(self):
        dlg = SettingsDialog(self.settings, self)
        if dlg.exec_() == QtWidgets.QDialog.Accepted:
            self.settings = dlg.apply()
            save_settings(self.settings)
            # Settings checkbox wins over a prior G session toggle.
            self._session_show_postgame = None
            apply_proxy_settings()
            self._fullscreen_override_exes = {
                x.lower()
                for x in self.settings.get("fullscreen_override_exes", [])
            }
            # Rebuild primary + mirrors from the new display plan (also
            # releases AppBars before re-parking so Apply cannot stack down).
            self._apply_display_plan(show_mirrors=True, prefer_saved_screen=False)
            self._init_fonts()
            self.update_timer.setInterval(int(self.settings.get("update_interval", 15)) * 1000)
            self._update_scroll_speed()
            self.cached_background = None
            self._cached_bg_key = None
            for mirror in self._mirrors:
                mirror.settings = self.settings
                mirror._fullscreen_override_exes = self._fullscreen_override_exes
                mirror.cached_background = None
                mirror._cached_bg_key = None
            self._slate_fp = None  # force strip rebuild after settings (colors/fonts/etc.)
            self.refresh_games()

    def toggle_pause(self):
        # Latch follows the visible state so P unpauses a hover pause,
        # and a key pause stays put after the pointer leaves the bar.
        self.paused = not self.paused
        self._key_paused = self.paused
        if not self.paused:
            self._follow_hold = False

    def _bump_speed(self, delta):
        speed = int(self.settings.get("speed", 10))
        new_speed = max(1, min(30, speed + int(delta)))
        if new_speed == speed:
            return
        self.settings["speed"] = new_speed
        save_settings(self.settings)
        self._update_scroll_speed()
        print(f"[NFL-TCKR] speed {new_speed}")

    def _effective_settings(self):
        """Persisted settings plus session-only overrides (not written to disk)."""
        s = dict(self.settings)
        if getattr(self, "_session_show_postgame", None) is not None:
            s["include_postgame_stats"] = bool(self._session_show_postgame)
        return s

    def _toggle_session_postgame(self):
        """G: flip post-game stats for this run only; leave saved settings alone."""
        current = bool(self._effective_settings().get("include_postgame_stats", False))
        self._session_show_postgame = not current
        print(
            f"[NFL-TCKR] post-game stats "
            f"{'on' if self._session_show_postgame else 'off'} (session)"
        )
        self._slate_fp = None
        self._request_slate(False)

    def _toggle_manual_hide(self):
        """H: roll the bar up, or restore if already rolled up."""
        if getattr(self, "_rolled_up", False):
            self._manual_hide = False
            self._suppress_auto_hide = True
            self._set_rolled_up(False)
            print("[NFL-TCKR] ticker shown (H)")
            return
        self._manual_hide = True
        self._suppress_auto_hide = False
        self._set_rolled_up(True)
        print("[NFL-TCKR] ticker hidden (H)")

    def refresh_games(self):
        if _cli_test:
            # Republish the fake slate; never hit ESPN in -test mode.
            self._publish_strip()
            return
        self._request_slate(True)

    def _advance_test_slate(self):
        """Tick fake live games, then rebuild cards via the normal strip path."""
        if not _cli_test or not self.games:
            return
        self._test_tick = getattr(self, "_test_tick", 0) + 1
        advance_test_games(self.games, self._test_tick)
        self._detect_scoring_alerts(self.games)
        self._publish_strip()

    def _request_slate(self, fetch):
        """Fetch off the UI thread. Card pixels are painted off the UI thread too."""
        if _cli_test:
            fetch = False
        if not fetch:
            self._publish_strip()
            return
        self._job_gen += 1
        self._pending_fetch = True
        if self._worker_busy:
            self._worker_pending = True
            return
        self._start_slate_worker(self._job_gen)

    def _start_slate_worker(self, gen):
        self._worker_busy = True
        self._worker_pending = False
        self._pending_fetch = False
        settings = dict(self.settings)

        thread = _SlateThread(lambda: None)

        def worker():
            payload = {
                "gen": gen,
                "fetch": True,
                "partial": False,
                "error": None,
                "games": None,
            }

            def on_live(games):
                # Scoreboard situation only. Summary and finals are still in flight.
                thread.result_ready.emit({
                    "gen": gen,
                    "fetch": True,
                    "partial": True,
                    "error": None,
                    "games": games,
                })

            try:
                games, leaders, standings, next_ko = fetch_nfl_games(
                    settings, on_live=on_live,
                )
                payload["games"] = games
                payload["league_leaders"] = leaders
                payload["standings"] = standings
                payload["next_kickoff"] = next_ko
            except Exception as e:
                payload["error"] = str(e)
            return payload

        thread._fn = worker
        self._slate_threads.append(thread)
        thread.result_ready.connect(self._on_slate, QtCore.Qt.QueuedConnection)
        thread.finished.connect(lambda t=thread: self._drop_slate_thread(t))
        thread.start()

    def _drop_slate_thread(self, thread):
        try:
            self._slate_threads.remove(thread)
        except ValueError:
            pass
        thread.deleteLater()

    def _on_partial_slate(self, payload):
        """Install the scoreboard situation before summary and final-game work.

        Scoreboard-first partials omit summary QB/drive fields; those are carried
        forward in `_merge_partial_live` so `_publish_strip` sees the same visual
        fingerprint and skips rebuild/install when the live card is unchanged.
        While ordered play steps are in flight, `_reapply_shown_plays` keeps the
        stepped situation as the single on-screen owner.
        """
        if payload.get("gen") != self._job_gen or payload.get("error"):
            return
        self._merge_partial_live(payload.get("games") or [])
        self._publish_strip()

    def _carry_summary_fields(self, fresh, prior):
        """Keep summary-only card fields across a scoreboard-first partial."""
        if not prior:
            return _normalize_break_situation(fresh)
        for key in _SUMMARY_CARRY_KEYS:
            new_val = fresh.get(key)
            old_val = prior.get(key)
            if old_val in (None, "", [], (), {}):
                continue
            if new_val in (None, "", [], (), {}):
                fresh[key] = old_val
            elif key.endswith("_qbs") and not new_val and old_val:
                fresh[key] = old_val
        # Situation can blank on the scoreboard-first pass the same way QB
        # rows do; carry prior ink so the fingerprint stays put. Break
        # normalization afterward drops stale possession at halftime.
        for key in _SITUATION_CARRY_KEYS:
            new_val = fresh.get(key)
            old_val = prior.get(key)
            if old_val in (None, "", [], (), {}):
                continue
            if new_val in (None, "", [], (), {}):
                fresh[key] = old_val
        if not (fresh.get("last_play") or "").strip() and (prior.get("last_play") or "").strip():
            fresh["last_play"] = prior.get("last_play")
        return _normalize_break_situation(fresh)

    def _merge_partial_live(self, live_games):
        if not live_games:
            return
        by_id = {str(g.get("game_id") or ""): g for g in live_games}
        prior_by_id = {
            str(g.get("game_id") or ""): g for g in (self.games or [])
        }
        if not self.games:
            merged = [_normalize_break_situation(g) for g in live_games]
        else:
            merged = []
            seen = set()
            for g in self.games:
                gid = str(g.get("game_id") or "")
                if gid in by_id:
                    merged.append(self._carry_summary_fields(by_id[gid], g))
                    seen.add(gid)
                elif g.get("state") == "in":
                    continue
                else:
                    merged.append(g)
            for g in live_games:
                gid = str(g.get("game_id") or "")
                if gid not in seen:
                    merged.append(self._carry_summary_fields(g, prior_by_id.get(gid)))
        # Note raw board clocks before play-step reapply overwrites status_detail.
        noted = {}
        for g in merged:
            gid = str(g.get("game_id") or "")
            if g.get("state") == "in" and gid:
                noted[gid] = self._note_board_clock(g)
        self._reapply_shown_plays(merged)
        for g in merged:
            gid = str(g.get("game_id") or "")
            if gid in noted:
                prev_board, board = noted[gid]
                self._apply_frozen_clock(g, prev_board=prev_board, board=board)
            _normalize_break_situation(g)
        self.games = merged

    @_gui_timed("slate-apply", min_ms=3.0)
    def _on_slate(self, payload):
        """Swap in a strip that was already painted. Scroll keeps using the old one until then."""
        if payload.get("partial"):
            self._on_partial_slate(payload)
            return
        stale = payload.get("gen") != self._job_gen
        self._worker_busy = False
        if payload.get("error"):
            print(f"[ESPN] {payload.get('error')}")
        if not stale and not payload.get("error"):
            games = payload.get("games") or []
            self._detect_scoring_alerts(games)
            self._reconcile_drive_plays(games)
            for g in games:
                _normalize_break_situation(g)
            self.games = games
            self._league_leaders = payload.get("league_leaders") or _empty_league_leaders()
            self._standings = payload.get("standings") or _empty_standings()
            self._next_kickoff = payload.get("next_kickoff")
            self._publish_strip()
            if payload.get("fetch"):
                self._apply_poll_interval(games)
                print(f"[NFL-TCKR] {len(self.games)} game(s) loaded")
        if self._worker_pending or stale:
            self._worker_pending = False
            self._start_slate_worker(self._job_gen)

    def _publish_strip(self):
        """Queue changed cards on the GUI thread — one paint per event-loop turn."""
        # Alert paints are time-critical; defer slate/card rebuilds until it ends.
        if self._current_alert is not None:
            self._strip_publish_deferred = True
            return
        self._strip_publish_deferred = False
        eff = self._effective_settings()
        layout = _layout_tuple(eff, self.ticker_height, self.dpr)
        if layout != self._card_cache_layout:
            self._card_cache = {}
            self._card_base_cache = {}
            self._card_cache_layout = layout
        live_ids = {g.get("game_id") for g in (self.games or [])}
        if self._card_base_cache:
            self._card_base_cache = {
                k: v for k, v in self._card_base_cache.items() if k[0] in live_ids
            }
        fp = _slate_fp(
            eff, self.games, self.qb_rotate_index,
            self.ticker_height, self.dpr,
            league_leaders=getattr(self, "_league_leaders", None),
            standings=getattr(self, "_standings", None),
            next_kickoff=getattr(self, "_next_kickoff", None),
        )
        if fp == self._slate_fp and self._scroll_entries:
            self._maybe_auto_hide_empty()
            return
        if fp == self._build_fp:
            return
        self._build_gen += 1
        gen = self._build_gen
        self._build_fp = fp
        games = list(self.games or [])
        jobs = _host_strip_jobs(self, games=games)
        if not jobs:
            image, _period = _render_strip(self, [])
            cards = [image] if image is not None and not image.isNull() else []
            self._install_scroll_cards(cards, {}, fp, complete=True)
            self._maybe_auto_hide_empty()
            return
        order = []
        misses = []
        cache = {}
        for key, kind, game, side in jobs:
            order.append(key)
            img = self._card_cache.get(key)
            if img is None:
                misses.append((key, kind, game, side))
            else:
                cache[key] = img
        self._build_order = order
        self._build_cache = cache
        if not misses:
            self._install_scroll_cards(
                [cache[k] for k in order if k in cache], cache, fp, complete=True,
            )
            return
        if not self._scroll_entries and not self._intro_hold:
            self._show_loading_card()
        # Keep prior images by strip index so unfinished slots stay on screen.
        self._build_cards = [img for img, _w in (self._scroll_entries or [])[1:]]
        self._build_jobs = misses
        self._build_i = 0
        self._build_host = _FontHost(self)
        # Painting runs off the GUI thread. A cold pregame card (team-name
        # glow) was holding this thread for ~100ms and skipping refreshes.
        QtCore.QTimer.singleShot(0, lambda g=gen: self._paint_one_build_card(g))

    def _drop_card_thread(self, thread):
        try:
            self._card_threads.remove(thread)
        except ValueError:
            pass
        thread.deleteLater()

    def _paint_one_build_card(self, gen):
        """Start one card paint off the GUI thread, then return to the scroll clock."""
        if gen != self._build_gen:
            return
        if self._card_paint_busy:
            return
        # Keep the GUI free for the scoring banner; resume after _finish_alert.
        if self._current_alert is not None:
            self._card_build_deferred = True
            return
        self._card_build_deferred = False
        jobs = self._build_jobs
        i = self._build_i
        if i >= len(jobs):
            self._finish_card_build(gen)
            return
        key, kind, game, side = jobs[i]
        host = self._build_host or self
        base = None
        bkey = None
        if (
            kind == "game"
            and game.get("state") in ("in", "post")
            and not bool(self.settings.get("glow_all"))
        ):
            bkey = _game_base_key(game, host.qb_rotate_index, self.settings)
            cached = self._card_base_cache.get(bkey)
            if cached is not None and not cached.isNull():
                base = cached.copy()
        self._card_paint_busy = True
        thread = _CardPaintThread({
            "gen": gen,
            "key": key,
            "kind": kind,
            "game": game,
            "side": side,
            "host": host,
            "base": base,
            "bkey": bkey,
        })
        self._card_threads.append(thread)
        thread.result_ready.connect(
            self._on_card_painted, QtCore.Qt.QueuedConnection,
        )
        thread.finished.connect(lambda t=thread: self._drop_card_thread(t))
        thread.start()

    def _queue_next_build_card(self, gen):
        """Start the next card paint after a short gap so VBlank can breathe."""
        if gen != self._build_gen:
            return
        if self._current_alert is not None:
            self._card_build_deferred = True
            return
        # ~1.5 refreshes @60Hz — enough for a scroll frame between card starts.
        QtCore.QTimer.singleShot(24, lambda g=gen: self._paint_one_build_card(g))

    def _on_card_painted(self, payload):
        """Cache one finished card; swap the strip when the build is done (or first load)."""
        handoff_t0 = time.perf_counter()
        self._card_paint_busy = False
        gen = payload.get("gen")
        if gen != self._build_gen:
            if self._build_jobs and self._build_i < len(self._build_jobs):
                self._queue_next_build_card(self._build_gen)
            return
        game = payload.get("game") or {}
        kind = payload.get("kind")
        side = payload.get("side")
        if payload.get("error"):
            label = (
                game.get("title")
                if kind in ("leaders", "standings")
                else game.get("game_id")
            )
            print(f"[CARD] {label}: {payload.get('error')}")
        else:
            img = payload.get("img")
            if img is not None and not img.isNull():
                self._build_cache[payload.get("key")] = img
            new_base = payload.get("new_base")
            bkey = payload.get("bkey")
            if bkey is not None and new_base is not None and not new_base.isNull():
                self._card_base_cache[bkey] = new_base
            ms = float(payload.get("ms") or 0.0)
            if ms >= 40.0:
                if kind == "game":
                    work = (
                        f"{game.get('away_abbr', '')}@{game.get('home_abbr', '')} "
                        f"{game.get('state', '')}"
                    )
                elif kind == "post":
                    work = f"post-{side}"
                else:
                    work = str(kind or "card")
                _dbg(f"card off-thread {work.strip()} {ms:.0f}ms")
        self._build_i += 1
        done = self._build_i >= len(self._build_jobs)
        # Alert: keep cache warm but do not pointer-swap / repaint the strip.
        if self._current_alert is not None:
            self._card_build_deferred = True
            self._note_gui_work("card-handoff", handoff_t0, min_ms=1.0)
            return
        # First load: progressive installs. Live refresh: one atomic swap at end
        # so mid-build width wobble does not hitch the scroll clock.
        if done or not self._scroll_entries:
            self._install_scroll_cards(
                self._cards_for_build_install(),
                dict(self._build_cache),
                self._build_fp,
                complete=done,
            )
        self._note_gui_work("card-handoff", handoff_t0, min_ms=1.0)
        if not done:
            self._queue_next_build_card(gen)
        else:
            self._finish_card_build(gen)

    def _cards_for_build_install(self):
        """New/cache hits plus prior images for slots not painted yet this build."""
        order = self._build_order
        cache = self._build_cache
        prev = self._build_cards or []
        cards = []
        for idx, key in enumerate(order):
            img = cache.get(key)
            if img is None and idx < len(prev):
                img = prev[idx]
            if img is not None and not img.isNull():
                cards.append(img)
        return cards

    def _finish_card_build(self, gen):
        if gen != self._build_gen:
            return
        self._build_jobs = []
        self._build_host = None
        self._build_cards = []
        # _install_scroll_cards(complete=True) already cleared _build_fp / set _slate_fp
        if self._build_fp is not None:
            self._install_scroll_cards(
                self._cards_for_build_install(),
                dict(self._build_cache),
                self._build_fp,
                complete=True,
            )

    def _loop_marker_entry(self):
        """NFL shield card that leads the loop. Cached until height or DPR changes."""
        key = (int(self.ticker_height), round(float(self.dpr), 3))
        if self._loop_marker is not None and self._loop_marker_key == key:
            return self._loop_marker
        img = build_loop_marker_card(self)
        dpr = float(img.devicePixelRatio()) or float(self.dpr) or 1.0
        width = max(1, int(round(img.width() / dpr)))
        self._loop_marker = (img, width)
        self._loop_marker_key = key
        return self._loop_marker

    def _show_loading_card(self):
        """One cheap card so the bar can scroll while the real cards are painted."""
        image, _period = _render_strip(self, [])
        if image is None or image.isNull():
            return
        dpr = float(image.devicePixelRatio()) or float(self.dpr) or 1.0
        width = max(1, int(round(image.width() / dpr)))
        gap = self._card_gap or max(29, int(round(self.ticker_height * 1.80)))
        self._card_gap = gap
        entries = [self._loop_marker_entry(), (image, width)]
        self._scroll_entries = entries
        self._strip_w = float(sum(w for _img, w in entries) + len(entries) * gap)
        self._scroll_entry_teams = [()] * len(entries)
        self._scroll_entry_meta = [None] * len(entries)
        if not self._intro_hold and not self._scroll_primed:
            self._prime_scroll_from_right()
        self.update()

    def _install_scroll_cards(self, cards, cache, fp, card_widths=None, complete=True):
        """Pointer-swap finished card images. No paint / scale / blur / compose."""
        work_t0 = time.perf_counter()
        h = int(self.ticker_height)
        space_pct = max(0, min(200, int(self.settings.get("game_spacing_percent", 100))))
        gap = max(29, int(round(h * 1.80 * (space_pct / 100.0))))
        dpr = float(self.dpr)
        entries = [self._loop_marker_entry()]
        for i, img in enumerate(cards):
            if img is None or img.isNull():
                continue
            if card_widths is not None and i < len(card_widths):
                entries.append((img, int(card_widths[i])))
            else:
                idpr = float(img.devicePixelRatio()) or dpr
                entries.append((img, max(1, int(round(img.width() / idpr)))))
        if not entries:
            if complete:
                self._build_fp = None
            return
        period = float(sum(w for _img, w in entries) + len(entries) * gap)
        old_period = self._strip_w
        if (
            old_period > 0
            and abs(old_period - period) > 1.0
            and self._scroll_primed
            and not self._intro_hold
        ):
            print(
                f"[HITCH] strip width {old_period:.0f}→{period:.0f}px "
                f"(scroll position rebased on card swap)",
                flush=True,
            )
        self._card_cache = _merged_card_cache(
            getattr(self, "_card_cache", None),
            cache,
            {g.get("game_id") for g in (self.games or [])},
        )
        self._scroll_entries = entries
        self._card_gap = gap
        self._strip_w = period
        # Keep scroll_offset continuous — never reset on a content rebuild.
        if not self._intro_hold:
            if not self._scroll_primed:
                self._prime_scroll_from_right()
            elif period > 0 and self.scroll_offset >= 0:
                if old_period > 0 and abs(old_period - period) > 0.5:
                    self.scroll_offset = self.scroll_offset % period
                elif self.scroll_offset >= period:
                    self.scroll_offset = self.scroll_offset % period
        if complete:
            self._slate_fp = fp
            self._build_fp = None
        self._tag_scroll_entries()
        if complete and getattr(self, "_follow_hold", False):
            nicks = _follow_nicks(self.settings)
            idx = int(getattr(self, "_follow_cycle_index", 0) or 0)
            if nicks:
                nick = nicks[idx % len(nicks)]
                self._center_team_card(nick)
        self.update()
        if complete:
            self._maybe_auto_hide_empty()
        self._note_gui_work("install-cards", work_t0, min_ms=3.0)

    def _job_team_nicks(self, kind, game, side):
        if kind in ("leaders", "standings"):
            return ()
        if kind == "game":
            return (
                get_team_nickname(game.get("away_name") or ""),
                get_team_nickname(game.get("home_name") or ""),
            )
        full = game.get("away_name") if side == "away" else game.get("home_name")
        return (get_team_nickname(full or ""),)

    def _job_game_id(self, kind, game, side):
        if kind in ("game", "post"):
            return str(game.get("game_id") or "")
        if kind == "standings":
            return str((game or {}).get("game_id") or "")
        return ""

    def _tag_scroll_entries(self):
        """Pair each strip card with the team nicknames drawn on it.

        Entry 0 is the loop marker. Game cards carry both teams so Follow
        can center that game rather than a post-game stats line.
        """
        jobs = list(_host_strip_jobs(self))
        tags = [()]
        metas = [None]
        card_n = max(0, len(self._scroll_entries) - 1)
        use = jobs if card_n == len(jobs) else jobs[:card_n]
        for _key, kind, game, side in use:
            tags.append(self._job_team_nicks(kind, game, side))
            pulse = ""
            if kind == "game":
                chrome = _red_zone_chrome(game)
                if chrome and chrome.get("pulse"):
                    pulse = chrome.get("side") or ""
            metas.append(
                {
                    "kind": kind,
                    "game_id": self._job_game_id(kind, game, side),
                    "rz_pulse": pulse if pulse in ("away", "home") else "",
                }
            )
        while len(tags) < len(self._scroll_entries):
            tags.append(())
            metas.append(None)
        self._scroll_entry_teams = tags[: len(self._scroll_entries)]
        self._scroll_entry_meta = metas[: len(self._scroll_entries)]

    def _center_scroll_entry_at(self, idx):
        """Place scroll entry idx in the middle of the bar. True if applied."""
        if idx is None or not self._scroll_entries or self._strip_w <= 0:
            return False
        if idx < 0 or idx >= len(self._scroll_entries):
            return False
        start = 0.0
        gap = float(self._card_gap)
        for i, (_img, cw) in enumerate(self._scroll_entries):
            if i == idx:
                view = float(max(1, self.width()))
                offset = start - (view - float(cw)) / 2.0
                period = float(self._strip_w)
                if period > 0:
                    offset %= period
                self.scroll_offset = offset
                self._scroll_primed = True
                if self._intro_hold:
                    self._intro_hold = False
                    intro = getattr(self, "_intro_timer", None)
                    if intro is not None and intro.isActive():
                        intro.stop()
                self.update()
                self._repaint_mirrors(vsync=False)
                return True
            start += float(cw) + gap
        return False

    def _center_team_card(self, nick):
        """Place the team's game card in the middle of the bar. True if found."""
        want = (nick or "").strip().lower()
        tags = getattr(self, "_scroll_entry_teams", None) or []
        if not want or not self._scroll_entries or self._strip_w <= 0:
            return False
        idx = None
        for i, team_nicks in enumerate(tags):
            if not any(str(t).lower() == want for t in team_nicks):
                continue
            idx = i
            if len(team_nicks) >= 2:
                break
        if idx is None:
            print(f"[NFL-TCKR] Follow: {nick} is not on the ticker")
            return False
        return self._center_scroll_entry_at(idx)

    def _jump_to_leaders(self):
        """Center the first Leaders card. No-op when Leaders are not on the strip."""
        jobs = _host_strip_jobs(self)
        job_idx = None
        for i, (_key, kind, _card, _side) in enumerate(jobs):
            if kind == "leaders":
                job_idx = i
                break
        if job_idx is None:
            return False
        # Entry 0 is the loop marker; job i maps to scroll entry i + 1.
        return self._center_scroll_entry_at(job_idx + 1)

    def _toggle_follow_team(self):
        """Cycle Follow team games and pause; advance on F; release when done."""
        nicks = _follow_nicks(self.settings)
        if not nicks:
            return
        if getattr(self, "_follow_hold", False):
            start = int(getattr(self, "_follow_cycle_index", 0) or 0)
            # Advance only through other Follow teams; wrap-complete → resume.
            for step in range(1, len(nicks)):
                idx = (start + step) % len(nicks)
                nick = nicks[idx]
                if self._center_team_card(nick):
                    self._follow_cycle_index = idx
                    self.paused = True
                    self._key_paused = True
                    self._follow_hold = True
                    return
            self.paused = False
            self._key_paused = False
            self._follow_hold = False
            return
        # First F from idle: start at index 0 (or first team found on strip).
        for i, nick in enumerate(nicks):
            if self._center_team_card(nick):
                self._follow_cycle_index = i
                self.paused = True
                self._key_paused = True
                self._follow_hold = True
                return
        print("[NFL-TCKR] Follow: no Follow team games on the ticker")

    def _prime_scroll_from_right(self):
        """Place the first card just off the right edge so the loop walks in."""
        if self._scroll_primed or self._intro_hold:
            return
        if not self._scroll_entries or self._strip_w <= 0:
            return
        self.scroll_offset = -float(max(1, self.width()))
        self._scroll_primed = True

    def _end_intro(self):
        self._intro_hold = False
        self._prime_scroll_from_right()
        self.update()
        self._repaint_mirrors(vsync=False)

    def _draw_intro_title(self, painter, w, h):
        text = "NFL-TCKR"
        font = QtGui.QFont(self.main_font)
        font.setPixelSize(max(16, int(h * 0.55)))
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QtGui.QColor("#FFD700"))
        fm = QtGui.QFontMetrics(font)
        tw = fm.horizontalAdvance(text)
        cap = fm.capHeight()
        if cap <= 0:
            cap = fm.ascent()
        x = (w - tw) // 2
        y = int(round(h / 2.0 + cap / 2.0))
        painter.drawText(x, y, text)

    def _apply_poll_interval(self, games):
        ms = _poll_interval_ms(self.settings, games)
        self.update_timer.setInterval(ms)
        self.update_timer.start()

    def _find_loaded_game(self, gid):
        gid = str(gid or "")
        for g in self.games or []:
            if str(g.get("game_id") or "") == gid:
                return g
        return None

    def _play_queue_busy(self, gid):
        return bool(self._play_steps.get(gid)) or gid in self._play_snap

    def _reapply_shown_plays(self, games):
        """Keep the stepped situation on screen while the play queue is busy.

        Slate payloads (partial or full) always bring the latest scoreboard
        situation. During ordered play-steps that situation can be ahead of or
        behind the play currently painted; re-applying `_play_shown` makes the
        play-step path the sole owner until the queue drains, so a same-play
        poll cannot flash a second down-and-distance over the card.
        """
        for g in games or []:
            gid = str(g.get("game_id") or "")
            shown = self._play_shown.get(gid)
            if shown and self._play_queue_busy(gid):
                g.update(shown)
            _normalize_break_situation(g)

    def _note_board_clock(self, game):
        """Record raw scoreboard detail before play paint can overwrite it.

        Returns (previous_board, current_board).
        """
        gid = str(game.get("game_id") or "")
        if not gid:
            return "", ""
        prev = (self._board_clock.get(gid) or "").strip()
        incoming = (game.get("status_detail") or "").strip()
        if incoming:
            self._board_clock[gid] = incoming
            return prev, incoming
        return prev, prev

    def _stamp_resolved_clock(self, game):
        """Write override or board clock onto the card when play-steps are idle."""
        gid = str(game.get("game_id") or "")
        if not gid or self._play_queue_busy(gid):
            return
        override = self._play_clock_override.get(gid)
        if override:
            game["status_detail"] = override
            return
        board = (self._board_clock.get(gid) or "").strip()
        if board:
            game["status_detail"] = board

    def _apply_frozen_clock(
        self,
        game,
        play_clock="",
        *,
        new_play=False,
        prev_board=None,
        board=None,
    ):
        """Resolve scoreboard vs play clock without flicker.

        Prefer the scoreboard whenever it is present and newer/equal (or a
        period break). Use a play clock only when a NEW play arrives while the
        scoreboard detail is unchanged from the previous poll (stuck) and the
        play clock differs. Keep that override until the board advances past
        it — never re-force a stale snap clock on later new=0 polls.
        """
        gid = str(game.get("game_id") or "")
        if not gid:
            return
        if prev_board is None or board is None:
            prev_board, board = self._note_board_clock(game)
        else:
            prev_board = (prev_board or "").strip()
            board = (board or "").strip()
            if board:
                self._board_clock[gid] = board

        override = self._play_clock_override.get(gid)
        if new_play:
            self._play_clock_override.pop(gid, None)
            override = None
            play_clock = (play_clock or "").strip()
            if (
                play_clock
                and board
                and prev_board
                and prev_board == board
                and play_clock != board
                and not _board_clock_covers_play(board, play_clock)
            ):
                override = play_clock
                self._play_clock_override[gid] = play_clock

        if override and board and _board_clock_covers_play(board, override):
            self._play_clock_override.pop(gid, None)
            override = None

        self._stamp_resolved_clock(game)

    def _paint_play_on_game(self, game, play):
        fields = _fields_from_play(play)
        if not fields:
            return
        game.update(fields)
        gid = str(game.get("game_id") or "")
        self._play_shown[gid] = {k: game.get(k) for k in _PLAY_SNAP_KEYS}

    def _enqueue_plays(self, game, plays):
        gid = str(game.get("game_id") or "")
        board_id = str(game.get("last_play_id") or "")
        newest = str((plays[-1] or {}).get("id") or "")
        # Rest on the scoreboard when it already describes the newest play.
        # If the drive list is ahead of a stale board, keep the last play.
        if not board_id or board_id == newest:
            snap = {k: game.get(k) for k in _PLAY_SNAP_KEYS}
            # Snap the raw board clock, not a stuck-board play override.
            board = self._board_clock.get(gid)
            if board:
                snap["status_detail"] = board
            self._play_snap[gid] = snap
        else:
            self._play_snap.pop(gid, None)
        pending = list(self._play_steps.get(gid) or [])
        idle = not pending
        pending.extend(plays)
        if idle:
            self._paint_play_on_game(game, pending.pop(0))
        self._play_steps[gid] = pending
        if pending or gid in self._play_snap:
            if not self._play_timer.isActive():
                self._play_timer.start()

    def _reconcile_drive_plays(self, games):
        """Seed on first sight. Later polls queue each new drive play in order."""
        ms = _poll_interval_ms(self.settings, games)
        live_ids = set()
        for g in games or []:
            if g.get("state") != "in":
                continue
            gid = str(g.get("game_id") or "")
            if not gid:
                continue
            live_ids.add(gid)
            plays = [p for p in (g.get("drive_plays") or []) if p.get("id")]
            # Note raw board clock before any play paint overwrites status_detail.
            prev_board, board = self._note_board_clock(g)
            clock_kw = {"prev_board": prev_board, "board": board}
            if not g.get("play_list_complete"):
                self._apply_frozen_clock(g, **clock_kw)
                _dbg(f"poll {ms}ms {gid} play=- new=0")
                continue
            last_id = plays[-1]["id"] if plays else "-"
            play_clock = _newest_play_clock(plays)
            seen = self._seen_drive_ids.get(gid)
            if seen is None:
                self._seen_drive_ids[gid] = {p["id"] for p in plays}
                self._apply_frozen_clock(g, play_clock, new_play=False, **clock_kw)
                _dbg(f"poll {ms}ms {gid} play={last_id} new=0")
                continue
            new = [p for p in plays if p["id"] not in seen]
            for p in new:
                seen.add(p["id"])
            if len(new) == 0:
                self._apply_frozen_clock(g, play_clock, new_play=False, **clock_kw)
                _dbg(f"poll {ms}ms {gid} play={last_id} new=0")
                continue
            if len(new) == 1:
                board_id = str(g.get("last_play_id") or "")
                if str(new[0].get("id") or "") != board_id:
                    self._paint_play_on_game(g, new[0])
                self._apply_frozen_clock(g, play_clock, new_play=True, **clock_kw)
                _dbg(f"poll {ms}ms {gid} play={new[0]['id']} new=1")
                continue
            self._apply_frozen_clock(g, play_clock, new_play=True, **clock_kw)
            _dbg(f"poll {ms}ms {gid} play={new[-1]['id']} new=1 n={len(new)}")
            self._enqueue_plays(g, new)
        for gid in list(self._play_steps):
            if gid not in live_ids:
                self._play_steps.pop(gid, None)
                self._play_snap.pop(gid, None)
                self._play_shown.pop(gid, None)
                self._board_clock.pop(gid, None)
                self._play_clock_override.pop(gid, None)
        for gid in list(self._board_clock):
            if gid not in live_ids:
                self._board_clock.pop(gid, None)
                self._play_clock_override.pop(gid, None)
        self._reapply_shown_plays(games)
        if not self._play_steps and not self._play_snap and self._play_timer.isActive():
            self._play_timer.stop()

    def _tick_play_steps(self):
        if not self._play_steps and not self._play_snap:
            self._play_timer.stop()
            return
        changed = False
        for gid in list(self._play_steps.keys()):
            steps = self._play_steps.get(gid) or []
            game = self._find_loaded_game(gid)
            if steps:
                play = steps.pop(0)
                self._play_steps[gid] = steps
                if game is not None:
                    self._paint_play_on_game(game, play)
                    changed = True
                continue
            snap = self._play_snap.pop(gid, None)
            self._play_steps.pop(gid, None)
            self._play_shown.pop(gid, None)
            if snap and game is not None:
                game.update(snap)
                board = (self._board_clock.get(gid) or "").strip()
                snap_clock = (snap.get("status_detail") or "").strip()
                if board and _board_clock_covers_play(board, snap_clock):
                    game["status_detail"] = board
                    self._play_clock_override.pop(gid, None)
                elif self._play_clock_override.get(gid):
                    game["status_detail"] = self._play_clock_override[gid]
                changed = True
        if not any(self._play_steps.values()) and not self._play_snap:
            self._play_timer.stop()
        if changed:
            self._publish_strip()

    def _on_games(self, games):
        new_games = games or []
        self._detect_scoring_alerts(new_games)
        self.games = new_games
        print(f"[NFL-TCKR] {len(self.games)} game(s) loaded")
        self._request_slate(False)

    def _detect_scoring_alerts(self, games):
        """Queue MLB-style flashes for newly seen ESPN scoringPlays (deduped by id)."""
        follow = _follow_nicks(self.settings)
        follow_only = bool(self.settings.get("follow_alerts_only", True)) and bool(follow)
        follow_set = {n.lower() for n in follow}
        toast_on = bool(self.settings.get("follow_score_toasts", False)) and bool(follow)
        for g in games:
            gid = str(g.get("game_id") or "")
            if not gid:
                continue
            plays = g.get("scoring_plays") or []
            drive_plays = g.get("drive_plays") or []
            # Seed on first sight so historical/finals don't spam on startup
            if gid not in self._seeded_games:
                for p in plays:
                    pid = p.get("id")
                    if pid:
                        self._seen_scoring_ids.add(f"{gid}:{pid}")
                self._mark_big_play_ids(gid, drive_plays)
                self._seeded_games.add(gid)
                continue
            # Only flash new plays while game is live (not pre; not replaying finals load)
            if g.get("state") != "in":
                for p in plays:
                    pid = p.get("id")
                    if pid:
                        self._seen_scoring_ids.add(f"{gid}:{pid}")
                self._mark_big_play_ids(gid, drive_plays)
                continue
            for p in plays:
                pid = p.get("id")
                if not pid:
                    continue
                key = f"{gid}:{pid}"
                if key in self._seen_scoring_ids:
                    continue
                self._seen_scoring_ids.add(key)
                team_full = p.get("team_full") or ""
                # Match scoring team to away/home full name when possible
                if str(p.get("team_id")) == str(g.get("away_id")):
                    team_full = g.get("away_name") or team_full
                elif str(p.get("team_id")) == str(g.get("home_id")):
                    team_full = g.get("home_name") or team_full
                nick = get_team_nickname(team_full) or p.get("team_abbr") or "TEAM"
                is_follow = nick.lower() in follow_set
                if follow_only and not is_follow:
                    if _is_touchdown_play(p):
                        _dbg(
                            f"SCORE FLASH skipped (follow only): {nick} ({key})"
                        )
                    continue
                headline = format_scoring_alert_headline(p, nick)
                detail = format_scoring_alert_message(p, nick)
                color = get_team_color(team_full, self.settings)
                self._alert_queue.append({
                    "headline": headline,
                    "detail": detail,
                    "text": detail,
                    "team_color": color,
                    "game_id": gid,
                    "play_id": pid,
                    "td_nick": nick if _is_touchdown_play(p) else "",
                })
                _dbg(f"SCORE FLASH queued: {headline} → {detail} ({key})")
                if toast_on and is_follow:
                    self._show_score_toast(headline, detail)
                if (
                    bool(self.settings.get("play_td_music", False))
                    and _is_touchdown_play(p)
                ):
                    self._play_td_music(nick)
            scoring_ids = {str(p.get("id")) for p in plays if p.get("id")}
            self._consider_big_plays(g, drive_plays, follow_set, scoring_ids)
        if self._current_alert is None and self._alert_queue:
            self._start_next_alert()

    def _mark_big_play_ids(self, gid, drive_plays):
        for play in drive_plays or []:
            pid = play.get("id")
            if pid:
                self._seen_big_play_ids.add(f"{gid}:{pid}")

    def _consider_big_plays(self, game, drive_plays, follow_set, scoring_ids):
        """Queue one scoring-style banner per new big play. No TD song."""
        gid = str(game.get("game_id") or "")
        alerts_on = bool(self.settings.get("big_play_alerts", True))
        for play in drive_plays or []:
            pid = str(play.get("id") or "")
            if not pid:
                continue
            key = f"{gid}:{pid}"
            if key in self._seen_big_play_ids:
                continue
            self._seen_big_play_ids.add(key)
            if not alerts_on or not follow_set:
                continue
            classified = _classify_big_play(game, play, follow_set, scoring_ids)
            if not classified:
                continue
            nick, headline, detail = classified
            full = _full_name_for_nick(game, nick)
            self._alert_queue.append({
                "headline": headline,
                "detail": detail,
                "text": detail,
                "team_color": get_team_color(full, self.settings),
                "game_id": gid,
                "play_id": pid,
                "td_nick": "",
                "replayable": False,
            })
            _dbg(f"BIG PLAY queued: {headline} → {detail} ({key})")

    def _ensure_td_player(self):
        """Qt media player for per-team TD clips."""
        if self._td_player is not None:
            return self._td_player
        if QMediaPlayer is None:
            return None
        player = QMediaPlayer(self)
        player.error.connect(self._on_td_player_error)
        self._td_player = player
        _load_td_music_clips()
        return player

    def _on_td_player_error(self, *_args):
        player = self._td_player
        if player is None:
            return
        print(f"[NFL-TCKR] TD music error: {player.errorString()}")

    def _play_td_music(self, nick, path=None, volume_pct=None, preview=False):
        """Play ~8s of the team's clip; fade from 7s–8s. Preview skips the banner."""
        self._stop_td_music()
        self._td_previewing = bool(preview)
        if path is None:
            path = _resolve_td_music_path(nick, self.settings)
        if volume_pct is None:
            volume_pct = _td_music_volume_pct(self.settings)
        try:
            volume_pct = max(0, min(100, int(volume_pct)))
        except (TypeError, ValueError):
            volume_pct = 100
        self._td_volume_pct = volume_pct
        if not path or not os.path.isfile(path):
            print(f"[NFL-TCKR] no TD clip for {nick} under {TD_CLIPS_DIR}")
            self._td_previewing = False
            return
        self._td_fade_started = False
        self._td_play_gen = int(getattr(self, "_td_play_gen", 0) or 0) + 1
        print(
            f"[NFL-TCKR] TD music: {nick} ← {os.path.basename(path)} "
            f"vol={volume_pct}"
        )
        if sys.platform == "win32" and self._play_td_music_mci(path):
            return
        self._play_td_music_qt(path)

    def _td_music_is_playing(self):
        """True while a TD clip is in its 8s window (incl. fade)."""
        return bool(self._td_fade_timer.isActive()) or bool(
            getattr(self, "_td_using_mci", False)
        )

    def _play_td_music_mci(self, path):
        """Windows MCI: open this team's file; fade timer stops at 8s."""
        path = os.path.normpath(path)
        _mci_send(f"close {_TD_MCI_ALIAS} wait", quiet_errors={263})
        self._td_mci_open = False
        ext = os.path.splitext(path)[1].lower()
        if ext == ".wav":
            err, _ = _mci_send(
                f'open "{path}" type waveaudio alias {_TD_MCI_ALIAS} wait'
            )
        else:
            err, _ = _mci_send(
                f'open "{path}" type mpegvideo alias {_TD_MCI_ALIAS} wait'
            )
        if err:
            err, _ = _mci_send(f'open "{path}" alias {_TD_MCI_ALIAS} wait')
        if err:
            return False
        _mci_send(f"set {_TD_MCI_ALIAS} time format milliseconds wait")
        base = max(0, min(1000, int(getattr(self, "_td_volume_pct", 100)) * 10))
        _mci_send(f"setaudio {_TD_MCI_ALIAS} volume to {base}")
        # No hard ``to`` cutoff — fade timer owns the 7–8s ramp and stop.
        err, _ = _mci_send(f"play {_TD_MCI_ALIAS}")
        if err:
            _mci_send(f"close {_TD_MCI_ALIAS} wait", quiet_errors={263})
            return False
        self._td_mci_open = True
        self._td_using_mci = True
        self._td_play_started_ms = self._elapsed.nsecsElapsed() / 1_000_000.0
        self._td_fade_timer.start()
        return True

    def _play_td_music_qt(self, path):
        """Play a per-team clip from the start (no seek)."""
        if QMediaPlayer is None or QMediaContent is None:
            print("[NFL-TCKR] TD music: QtMultimedia not available")
            return
        player = self._ensure_td_player()
        if player is None:
            return
        self._td_using_mci = False
        try:
            player.stop()
        except Exception:
            pass
        player.setVolume(max(0, min(100, int(getattr(self, "_td_volume_pct", 100)))))
        player.setMedia(QMediaContent(QtCore.QUrl.fromLocalFile(path)))
        player.play()
        self._td_play_started_ms = self._elapsed.nsecsElapsed() / 1_000_000.0
        self._td_fade_timer.start()

    def _cycle_td_music_test(self):
        """A: play the next team's TD clip for the full 8s + fade (like a real TD)."""
        now = self._elapsed.nsecsElapsed() / 1_000_000.0
        last = float(getattr(self, "_td_test_last_ms", 0.0) or 0.0)
        if last and (now - last) < 600.0:
            print("[NFL-TCKR] TD music test: ignored duplicate A")
            return
        # Let the current clip finish (incl. fade) before advancing — same
        # experience as a real TD; don't cut it short by mashing A.
        if self._td_music_is_playing():
            print("[NFL-TCKR] TD music test: wait for current 8s clip to finish")
            return
        self._td_test_last_ms = now
        teams = _td_music_team_order()
        if not teams:
            print("[NFL-TCKR] TD music test: no clips in audio/td/")
            return
        idx = int(getattr(self, "_td_test_index", 0) or 0) % len(teams)
        nick = teams[idx]
        self._td_test_index = (idx + 1) % len(teams)
        print(
            f"[NFL-TCKR] TD music test {idx + 1}/{len(teams)}: {nick} "
            f"(8s + fade) → next #{self._td_test_index + 1}"
        )
        self._play_td_music(nick)

    def _tick_td_music_fade(self):
        now = self._elapsed.nsecsElapsed() / 1_000_000.0
        elapsed = now - float(self._td_play_started_ms or now)
        if elapsed < TD_MUSIC_FULL_MS:
            return
        if elapsed >= TD_MUSIC_MS:
            self._stop_td_music()
            return
        remain = max(0.0, TD_MUSIC_MS - elapsed)
        frac = remain / float(TD_MUSIC_FADE_MS)
        self._td_fade_started = True
        base = max(0, min(100, int(getattr(self, "_td_volume_pct", 100))))
        if getattr(self, "_td_using_mci", False):
            vol = int(round(base * 10.0 * frac))
            _mci_send(f"setaudio {_TD_MCI_ALIAS} volume to {max(0, min(1000, vol))}")
            return
        player = self._td_player
        if player is None:
            self._td_fade_timer.stop()
            return
        player.setVolume(max(0, min(100, int(round(base * frac)))))

    def _stop_td_preview(self):
        """Stop a settings preview without cutting off a real touchdown clip."""
        if not getattr(self, "_td_previewing", False):
            return
        self._stop_td_music()

    def _stop_td_music(self, stop_only=False):
        self._td_fade_timer.stop()
        self._td_fade_started = False
        self._td_previewing = False
        if getattr(self, "_td_using_mci", False) or getattr(self, "_td_mci_open", False):
            _mci_send(f"stop {_TD_MCI_ALIAS} wait", quiet_errors={263})
            _mci_send(f"close {_TD_MCI_ALIAS} wait", quiet_errors={263})
            self._td_using_mci = False
            self._td_mci_open = False
            if not stop_only:
                _dbg("TD music stopped")
            return
        player = self._td_player
        if player is None:
            return
        try:
            player.stop()
            player.setVolume(100)
        except Exception:
            pass
        if not stop_only:
            _dbg("TD music stopped")

    def _show_score_toast(self, headline, detail):
        """Optional Windows tray balloon when a Follow team scores."""
        tray = getattr(self, "tray", None)
        if tray is None:
            return
        try:
            tray.showMessage(
                str(headline or "NFL-TCKR"),
                str(detail or ""),
                QtWidgets.QSystemTrayIcon.Information,
                5000,
            )
        except Exception as e:
            print(f"[NFL-TCKR] toast failed: {e}")

    def _start_next_alert(self):
        if not self._alert_queue:
            return
        self._current_alert = self._alert_queue.pop(0)
        if self._current_alert.get("replayable", True):
            self._last_scoring_alert = dict(self._current_alert)
        self._alert_layers = {}
        self._alert_phase = "in"
        self._alert_phase_start = self._elapsed.nsecsElapsed() / 1_000_000.0
        self._alert_timer.start(self._scroll_timer_interval_ms)
        _dbg(
            f"SCORE FLASH showing: "
            f"{self._current_alert.get('headline')} → "
            f"{self._current_alert.get('detail')}"
        )
        self.update()

    def _advance_alert_phase(self, now_ms):
        """Step the scoring banner. Returns False once the banner has finished."""
        if self._current_alert is None:
            return False
        elapsed = now_ms - self._alert_phase_start
        hold_ms = float(self.settings.get("scoring_alert_duration_ms", SCORE_ALERT_HOLD_MS))
        if self._alert_phase == "in" and elapsed >= SCORE_ALERT_IN_MS:
            self._alert_phase = "hold"
            self._alert_phase_start = now_ms
        elif self._alert_phase == "hold" and elapsed >= hold_ms:
            self._alert_phase = "out"
            self._alert_phase_start = now_ms
        elif self._alert_phase == "out" and elapsed >= SCORE_ALERT_OUT_MS:
            self._finish_alert()
            return False
        return self._current_alert is not None

    def _tick_alert(self):
        # The scroll clock paints the sweep. This timer is only a fallback
        # when neither VBlank nor the scroll timer is running.
        vblank = hasattr(self, "_vblank_driver") and self._vblank_driver.isRunning()
        if vblank or self.scroll_timer.isActive():
            return
        now_ms = self._elapsed.nsecsElapsed() / 1_000_000.0
        if not self._advance_alert_phase(now_ms):
            return
        self.update()
        self._repaint_mirrors(vsync=False)

    def _resume_work_after_alert(self):
        """Run slate/card work that was held back so the banner stayed smooth."""
        if self._current_alert is not None:
            return
        if self._strip_publish_deferred:
            self._strip_publish_deferred = False
            self._card_build_deferred = False
            QtCore.QTimer.singleShot(0, self._publish_strip)
            return
        if self._card_build_deferred:
            self._card_build_deferred = False
            gen = self._build_gen
            QtCore.QTimer.singleShot(0, lambda g=gen: self._paint_one_build_card(g))

    def _finish_alert(self):
        self._alert_timer.stop()
        self._current_alert = None
        self._alert_phase = "idle"
        self._alert_layers = {}
        self.update()
        self._repaint_mirrors(vsync=False)
        if self._alert_queue:
            QtCore.QTimer.singleShot(250, self._start_next_alert)
        else:
            self._resume_work_after_alert()

    def _fit_alert_font(self, text, w, h):
        """Largest bold ticker font that fits the banner text (same rules as before)."""
        family = load_ticker_font()
        min_px = max(10, int(h * 0.25))
        max_px = int(h * 0.58)
        font_px = min_px
        for candidate in range(max_px, min_px - 1, -1):
            f = QtGui.QFont(family)
            f.setPixelSize(candidate)
            f.setBold(True)
            if QtGui.QFontMetrics(f).horizontalAdvance(text) <= w - 32:
                font_px = candidate
                break
        af = QtGui.QFont(family)
        af.setPixelSize(font_px)
        af.setBold(True)
        return af

    def _alert_text_image(self, text, w, h, dpr):
        """Rasterize centered gold banner text once; reused every alert frame."""
        dpr = max(1.0, float(dpr or 1.0))
        pw = max(1, int(round(w * dpr)))
        ph = max(1, int(round(h * dpr)))
        img = QtGui.QImage(pw, ph, QtGui.QImage.Format_ARGB32_Premultiplied)
        img.setDevicePixelRatio(dpr)
        img.fill(QtCore.Qt.transparent)
        if not text:
            return img
        af = self._fit_alert_font(text, w, h)
        fm = QtGui.QFontMetrics(af)
        tw = fm.horizontalAdvance(text)
        tx = (w - tw) // 2
        br = fm.boundingRect("ABCWMgy0123456789")
        ty = (h - br.height()) // 2 - br.top()
        p = QtGui.QPainter(img)
        p.setFont(af)
        p.setPen(QtGui.QColor("#FFD700"))
        p.drawText(tx, ty, text)
        p.end()
        return img

    def _alert_bg_image(self, team_color, w, h, dpr):
        """Team-color fill + vignette at full strength; frame alpha via setOpacity."""
        dpr = max(1.0, float(dpr or 1.0))
        pw = max(1, int(round(w * dpr)))
        ph = max(1, int(round(h * dpr)))
        img = QtGui.QImage(pw, ph, QtGui.QImage.Format_ARGB32_Premultiplied)
        img.setDevicePixelRatio(dpr)
        img.fill(QtCore.Qt.transparent)
        p = QtGui.QPainter(img)
        tc = QtGui.QColor(team_color)
        tc.setAlphaF(0.82)
        p.fillRect(0, 0, w, h, tc)
        vign = QtGui.QLinearGradient(0, 0, 0, h)
        vign.setColorAt(0.0, QtGui.QColor(0, 0, 0, 110))
        vign.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
        p.fillRect(0, 0, w, h, vign)
        p.end()
        return img

    def _alert_layers_for(self, alert, w, h, dpr):
        """Cached banner bitmaps for this alert size (appearance unchanged)."""
        dpr_key = round(max(1.0, float(dpr or 1.0)), 3)
        key = (int(w), int(h), dpr_key)
        cache = self._alert_layers.get(key)
        token = (
            alert.get("team_color"),
            alert.get("headline"),
            alert.get("detail"),
            alert.get("text"),
        )
        if cache is not None and cache.get("token") == token:
            return cache
        headline = (
            alert.get("headline")
            or alert.get("detail")
            or alert.get("text")
            or ""
        )
        detail = alert.get("detail") or alert.get("text") or ""
        layers = {
            "token": token,
            "bg": self._alert_bg_image(alert["team_color"], w, h, dpr_key),
            "headline": self._alert_text_image(headline, w, h, dpr_key),
            "detail": self._alert_text_image(detail, w, h, dpr_key),
        }
        self._alert_layers[key] = layers
        return layers

    def _render_scoring_alert(self, painter, phase, phase_elapsed_ms, w=None, h=None, dpr=None):
        """Full-bar team-color flash with sweep reveal (borrowed from MLB-TCKR)."""
        alert = self._current_alert
        if alert is None:
            return
        if w is None:
            w = self.width()
        if h is None:
            h = self.height()
        if dpr is None:
            dpr = float(getattr(self, "dpr", 1.0) or 1.0)
        if phase == "in":
            bg_a = min(1.0, phase_elapsed_ms / 200.0)
        elif phase == "hold":
            bg_a = 1.0
        else:
            bg_a = max(0.0, 1.0 - phase_elapsed_ms / SCORE_ALERT_OUT_MS)
        if bg_a <= 0.01:
            return

        layers = self._alert_layers_for(alert, w, h, dpr)
        # Hold: headline for SCORE_ALERT_HEADLINE_MS, then detail. Slide-in
        # shows headline; slide-out keeps the detail that was already up.
        if phase == "out" or (
            phase == "hold" and phase_elapsed_ms >= SCORE_ALERT_HEADLINE_MS
        ):
            text_img = layers["detail"]
        else:
            text_img = layers["headline"]

        painter.setOpacity(bg_a)
        painter.drawImage(0, 0, layers["bg"])

        if phase == "in":
            t = min(phase_elapsed_ms, float(SCORE_ALERT_IN_MS))
            sweep_x = (w + 40) * (1.0 - t / SCORE_ALERT_IN_MS) - 20
            painter.setOpacity(0.22 * bg_a)
            painter.drawImage(0, 0, text_img)
            left_w = max(0.0, sweep_x)
            if left_w > 0:
                painter.save()
                # Match prior drawText: revealed gold is fully opaque.
                painter.setOpacity(1.0)
                painter.setClipRect(QtCore.QRectF(0, 0, left_w, h))
                painter.drawImage(0, 0, text_img)
                painter.restore()
            beam_w = max(1, int(w * 0.08))
            painter.setOpacity(1.0)
            beam = QtGui.QLinearGradient(sweep_x - beam_w, 0, sweep_x + beam_w, 0)
            beam.setColorAt(0.0, QtGui.QColor(255, 215, 0, 0))
            beam.setColorAt(0.5, QtGui.QColor(255, 255, 220, int(200 * bg_a)))
            beam.setColorAt(1.0, QtGui.QColor(255, 215, 0, 0))
            painter.fillRect(QtCore.QRectF(sweep_x - beam_w, 0, beam_w * 2, h), beam)
        else:
            # Gentle pulse on hold — same scale math, rasterized text.
            if phase == "hold":
                pulse = 1.0 + 0.03 * abs(((phase_elapsed_ms / 400.0) % 2) - 1)
                painter.save()
                painter.setOpacity(bg_a)
                painter.translate(w / 2, h / 2)
                painter.scale(pulse, pulse)
                painter.translate(-w / 2, -h / 2)
                painter.drawImage(0, 0, text_img)
                painter.restore()
            else:
                painter.setOpacity(bg_a)
                painter.drawImage(0, 0, text_img)
        painter.setOpacity(1.0)

    def _rotate_qb(self):
        self.qb_rotate_index += 1
        if self.games or getattr(self, "_next_kickoff", None):
            self._request_slate(False)

    def _update_scroll_speed(self):
        """Logical px/ms + fixed px per display refresh (VBlank or timer tick)."""
        raw = float(self.settings.get("speed", 5))
        self._scroll_speed_px_per_ms = (raw * 0.35) / 16.667
        # Prefer full refresh period so VBlank and steady QTimer look the same speed.
        period = float(
            getattr(self, "_vblank_period_ms", 0)
            or getattr(self, "_scroll_timer_interval_ms", 16)
            or 16
        )
        self._scroll_step_px = self._scroll_speed_px_per_ms * period

    def _vblank_owns_clock(self):
        return (
            hasattr(self, "_vblank_driver")
            and self._vblank_driver.isRunning()
            and not self.paused
            and self._current_alert is None
        )

    def _on_vblank_failed(self, reason):
        print(f"[TICKER] VBlank driver stopped ({reason}) — QTimer fallback")
        self._ensure_scroll_timer(force=True)

    def _ensure_scroll_timer(self, force=False):
        """Start QTimer scroll if VBlank is dead or force=True."""
        vblank_running = (
            hasattr(self, "_vblank_driver") and self._vblank_driver.isRunning()
        )
        if vblank_running and not force:
            return
        if force and vblank_running:
            try:
                self._vblank_driver.stop()
            except Exception:
                pass
        if force or not self.scroll_timer.isActive():
            self._last_frame_ms = self._elapsed.nsecsElapsed() / 1_000_000.0
            self.scroll_timer.start(self._scroll_timer_interval_ms)
            if force:
                print(
                    f"[TICKER] Scroll timer fallback active "
                    f"({self._scroll_timer_interval_ms} ms)"
                )

    def event(self, event):
        if event.type() == _GUI_WAKE_EVENT_TYPE:
            code = getattr(event, "code", 0)
            if code == _GUI_WAKE_SCROLL:
                posted = float(getattr(self, "_vblank_posted_mono", 0.0) or 0.0)
                self._vblank_queue_ms = (
                    (time.perf_counter() - posted) * 1000.0 if posted > 0 else 0.0
                )
                self._vblank_scroll_pending = False
                self._tick_scroll(_vsync=True)
            elif code == _GUI_WAKE_VBLANK_FAIL:
                self._on_vblank_failed(
                    getattr(self, "_vblank_fail_reason", "") or "unknown"
                )
            return True
        return super().event(event)

    def _slate_fingerprint(self):
        return _slate_fp(
            self._effective_settings(), self.games, self.qb_rotate_index,
            self.ticker_height, self.dpr,
            league_leaders=getattr(self, "_league_leaders", None),
            standings=getattr(self, "_standings", None),
            next_kickoff=getattr(self, "_next_kickoff", None),
        )

    def _rebuild_cards(self):
        """Schedule a sliced GUI-thread card rebuild (one card per event-loop turn)."""
        self._request_slate(False)

    def _note_gui_work(self, name, started, min_ms=3.0):
        """Remember a GUI-thread chunk that might have stalled the scroll."""
        dur = (time.perf_counter() - started) * 1000.0
        if dur < min_ms:
            return dur
        log = getattr(self, "_gui_work_log", None)
        if log is None:
            log = []
            self._gui_work_log = log
        log.append((time.perf_counter(), str(name), dur))
        if len(log) > 48:
            del log[:-48]
        return dur

    def _report_scroll_hitch(self, tick_dt, dx, paused, reason, vsync):
        """Print when a scroll frame arrives late, and name the work in the gap.

        VBlank advances a fixed step and drops wakes the GUI has not consumed,
        so a stall looks like a pause rather than a jump. queue is how long
        the wake sat before this tick: large queue means the GUI was busy,
        a tiny queue with a large gap means DwmFlush itself was late.
        """
        drops = int(getattr(self, "_vblank_drops", 0) or 0)
        self._vblank_drops = 0
        if tick_dt is None or self._intro_hold:
            return
        period = float(getattr(self, "_vblank_period_ms", 0) or 16.7)
        # Alert frames intentionally pause scroll and repaint the banner; only
        # flag severe stalls, and at most once every 2s, so logs stay useful.
        if paused and reason == "alert":
            if tick_dt < max(90.0, period * 5.0):
                return
            now_gate = time.perf_counter()
            if now_gate - float(self._last_alert_hitch_t or 0.0) < 2.0:
                return
            self._last_alert_hitch_t = now_gate
        elif tick_dt < max(28.0, period * 2.0):
            return
        now = time.perf_counter()
        window = tick_dt / 1000.0 + 0.008
        items = [
            f"{name} {dur:.1f}ms"
            for ts, name, dur in (self._gui_work_log or [])
            if now - ts <= window
        ]
        queue = float(getattr(self, "_vblank_queue_ms", 0.0) or 0.0) if vsync else 0.0
        if items:
            why = "; ".join(items)
        elif self._card_paint_busy or (
            self._build_jobs and self._build_i < len(self._build_jobs)
        ):
            why = "card rebuild in flight (GUI handoff / thread churn)"
        elif queue >= 8.0:
            why = "GUI busy, no tagged work in the gap"
        elif vsync:
            why = "VBlank late (DwmFlush gap, GUI idle)"
        else:
            why = "QTimer late, no tagged work in the gap"
        if paused:
            why = f"paused:{reason}; {why}"
        clock = "VBlank" if vsync else "QTimer"
        print(
            f"[HITCH] gap={tick_dt:.1f}ms ({tick_dt / period:.1f}× {period:.1f}ms) "
            f"clock={clock} queue={queue:.1f}ms drops={drops} "
            f"dx={dx:.2f}px offset={self.scroll_offset:.0f} | {why}",
            flush=True,
        )

    def _finish_paint_profile(self, paint_t0, paint_dt):
        cost = (time.perf_counter() - paint_t0) * 1000.0
        self._note_gui_work("paint", paint_t0, min_ms=3.0)
        if _NFL_SCROLL_DEBUG:
            self._scroll_dbg_note_paint(paint_dt, cost)

    def _scroll_dbg_note_tick(self, tick_dt_ms, dx_px, paused, reason=""):
        """Accumulate timer-tick samples; emit SPIKE + ~1s summary."""
        if not _NFL_SCROLL_DEBUG:
            return
        self._scroll_dbg_n_ticks += 1
        if paused:
            self._scroll_dbg_n_paused += 1
        if tick_dt_ms is None:
            self._scroll_dbg_maybe_flush()
            return
        if not paused:
            self._scroll_dbg_tick_dts.append(tick_dt_ms)
            self._scroll_dbg_deltas_px.append(dx_px)
        target = float(getattr(self, "_vblank_period_ms", 0) or self._scroll_timer_interval_ms or 16.0)
        # 1.5× catches soft cadence hits the old 2× threshold missed (user jitter 3–7 ms)
        if tick_dt_ms > 1.5 * target:
            self._scroll_dbg_spikes += 1
            pause_note = f" paused={reason or 'yes'}" if paused else ""
            _scroll_dbg(
                f"SPIKE tick dt={tick_dt_ms:.1f}ms "
                f"(target {target:.0f}ms, {tick_dt_ms / target:.1f}×) "
                f"dx={dx_px:.2f}px offset={self.scroll_offset:.1f}"
                f"{pause_note}"
            )
        self._scroll_dbg_maybe_flush()

    def _scroll_dbg_note_paint(self, paint_dt_ms, paint_cost_ms):
        if not _NFL_SCROLL_DEBUG:
            return
        self._scroll_dbg_n_paints += 1
        if paint_dt_ms is not None:
            self._scroll_dbg_paint_dts.append(paint_dt_ms)
            # Paint cadence often ~display Hz (~16ms @60Hz); spike vs 1.5× VBlank budget
            vblank_ms = 1000.0 / max(20.0, self._display_hz)
            if paint_dt_ms > 1.5 * vblank_ms:
                _scroll_dbg(
                    f"SPIKE paint interval={paint_dt_ms:.1f}ms "
                    f"(~{vblank_ms:.1f}ms VBlank, {paint_dt_ms / vblank_ms:.1f}×) "
                    f"cost={paint_cost_ms:.2f}ms offset={self.scroll_offset:.1f}"
                )
        self._scroll_dbg_paint_costs.append(paint_cost_ms)
        self._scroll_dbg_maybe_flush()

    def _scroll_dbg_maybe_flush(self):
        now = time.monotonic()
        if now - self._scroll_dbg_win_t0 < 1.0:
            return
        win_s = now - self._scroll_dbg_win_t0
        t_mn, t_avg, t_mx, t_jit, t_sd = _scroll_dbg_stats(self._scroll_dbg_tick_dts)
        p_mn, p_avg, p_mx, p_jit, p_sd = _scroll_dbg_stats(self._scroll_dbg_paint_dts)
        c_mn, c_avg, c_mx, _, _ = _scroll_dbg_stats(self._scroll_dbg_paint_costs)
        d_mn, d_avg, d_mx, _, _ = _scroll_dbg_stats(self._scroll_dbg_deltas_px)
        target = float(getattr(self, "_vblank_period_ms", 0) or self._scroll_timer_interval_ms or 16.0)
        pause_state = (
            "alert" if self._current_alert is not None
            else ("hover/space" if self.paused else "run")
        )
        clock = (
            "VBlank"
            if (
                hasattr(self, "_vblank_driver")
                and self._vblank_driver.isRunning()
                and not self.scroll_timer.isActive()
            )
            else "QTimer"
        )

        def _f(v, places=1):
            return f"{v:.{places}f}" if v is not None else "—"

        parts = [
            f"{win_s:.2f}s",
            f"ticks={self._scroll_dbg_n_ticks}",
            f"paints={self._scroll_dbg_n_paints}",
            f"paused_ticks={self._scroll_dbg_n_paused}",
            f"now={pause_state}",
            f"clock={clock}",
            f"target={target:.1f}ms",
            f"step={self._scroll_step_px:.3f}px",
        ]
        if t_avg is not None:
            parts.append(
                f"tick dt min/avg/max/jitter/stdev="
                f"{_f(t_mn)}/{_f(t_avg)}/{_f(t_mx)}/{_f(t_jit)}/{_f(t_sd)}ms"
            )
            parts.append(f"spikes(>1.5×)={self._scroll_dbg_spikes}")
        if p_avg is not None:
            parts.append(
                f"paint dt min/avg/max/jitter="
                f"{_f(p_mn)}/{_f(p_avg)}/{_f(p_mx)}/{_f(p_jit)}ms"
            )
        if c_avg is not None:
            parts.append(f"paint cost avg/max={_f(c_avg, 2)}/{_f(c_mx, 2)}ms")
        if d_avg is not None:
            parts.append(
                f"dx min/avg/max={_f(d_mn, 2)}/{_f(d_avg, 2)}/{_f(d_mx, 2)}px "
                f"offset={self.scroll_offset:.1f}"
            )
        _scroll_dbg(" | ".join(parts))

        self._scroll_dbg_win_t0 = now
        self._scroll_dbg_tick_dts = []
        self._scroll_dbg_paint_dts = []
        self._scroll_dbg_paint_costs = []
        self._scroll_dbg_deltas_px = []
        self._scroll_dbg_spikes = 0
        self._scroll_dbg_n_ticks = 0
        self._scroll_dbg_n_paints = 0
        self._scroll_dbg_n_paused = 0

    def _rz_pulse_visible(self):
        """True when an inside-the-10 lamp is on the main bar or a mirror.

        Same intersection test as the scroll paint. Steady red-zone bars
        (opponent's 20 through 11) are baked into the card and return False.
        """
        if getattr(self, "_rolled_up", False):
            return False
        entries = self._scroll_entries
        metas = getattr(self, "_scroll_entry_meta", None) or []
        if not entries or self._strip_w <= 0:
            return False
        if not any(_scroll_pulse_side(metas, i) for i in range(len(entries))):
            return False
        period = float(self._strip_w)
        gap = float(self._card_gap or 0)
        views = [(float(self.scroll_offset), float(self.width()))]
        for mirror in getattr(self, "_mirrors", []) or []:
            try:
                if not mirror.isVisible():
                    continue
                views.append(
                    (float(mirror.effective_scroll_offset()), float(mirror.width()))
                )
            except Exception:
                continue
        for offset, view_w in views:
            if view_w <= 0:
                continue
            for lap in (0.0, period):
                x = lap - offset
                for i, (_img, cw) in enumerate(entries):
                    cw = float(cw)
                    if x + cw > 0.0 and x < view_w and _scroll_pulse_side(metas, i):
                        return True
                    x += cw + gap
                    if x >= view_w:
                        break
        return False

    def _tick_scroll(self, _vsync=False):
        """Advance one frame. VBlank: fixed px/refresh + sync repaint (no catch-up)."""
        now_ms = self._elapsed.nsecsElapsed() / 1_000_000.0
        tick_dt = (now_ms - self._last_frame_ms) if self._last_frame_ms > 0 else None
        dx = 0.0
        hitch_paused = True
        hitch_reason = "intro"
        try:
            if self._current_alert is not None:
                # Paint the sweep on this refresh. update() was missing the
                # frame, so the banner never appeared to animate.
                self._advance_alert_phase(now_ms)
                hitch_reason = "alert"
                self._last_frame_ms = now_ms
                self._scroll_dbg_note_tick(tick_dt, 0.0, paused=True, reason="alert")
                if self._current_alert is not None:
                    if _vsync:
                        self.repaint()
                    else:
                        self.update()
                    self._repaint_mirrors(vsync=_vsync)
                return
            if self._intro_hold:
                self._last_frame_ms = now_ms
                self._scroll_dbg_note_tick(tick_dt, 0.0, paused=True, reason="intro")
                if _vsync:
                    self.repaint()
                else:
                    self.update()
                self._repaint_mirrors(vsync=_vsync)
                return
            if not self._scroll_primed:
                self._prime_scroll_from_right()
            if self.paused or not self._scroll_entries or self._strip_w <= 0:
                hitch_reason = "hover/space" if self.paused else "no-strip"
                self._last_frame_ms = now_ms
                self._scroll_dbg_note_tick(tick_dt, 0.0, paused=True, reason=hitch_reason)
                # self.paused (P/Space, hover, Follow) skips the scroll step.
                # The same VBlank or QTimer clock keeps firing; repaint only
                # while an inside-the-10 lamp is on screen so the sine keeps
                # moving and a static pause does not gain a second timer.
                if self.paused and self._rz_pulse_visible():
                    if _vsync:
                        self.repaint()
                    else:
                        self.update()
                    self._repaint_mirrors(vsync=_vsync)
                elif not self.paused:
                    self._repaint_mirrors(vsync=_vsync)
                return

            hitch_paused = False
            hitch_reason = ""
            if _vsync:
                # Missed VBlanks skipped (no multi-step catch-up jump). A late
                # tick therefore pauses the strip; [HITCH] names the cause.
                dx = self._scroll_step_px if self._scroll_step_px > 0 else 0.0
            else:
                # QTimer fallback: wall-clock dt so short timer intervals keep speed
                if self._last_frame_ms > 0 and tick_dt is not None:
                    dt = min(tick_dt, 100.0)
                    dx = self._scroll_speed_px_per_ms * dt
                else:
                    dx = self._scroll_step_px if self._scroll_step_px > 0 else 0.0

            self.scroll_offset += dx
            while self.scroll_offset >= self._strip_w:
                self.scroll_offset -= self._strip_w
            self._last_frame_ms = now_ms
            self._scroll_dbg_note_tick(tick_dt, dx, paused=False)
            # VBlank: paint NOW so the backing store is ready before the next
            # compositor deadline. update() is low-priority and used to land late.
            if _vsync:
                self.repaint()
            else:
                self.update()
            self._repaint_mirrors(vsync=_vsync)
        finally:
            self._report_scroll_hitch(
                tick_dt, dx, hitch_paused, hitch_reason, _vsync,
            )

    def paintEvent(self, event):
        _paint_t0 = time.perf_counter()
        paint_dt = None
        if _NFL_SCROLL_DEBUG:
            now_ms = self._elapsed.nsecsElapsed() / 1_000_000.0
            if self._scroll_dbg_last_paint_ms > 0:
                paint_dt = now_ms - self._scroll_dbg_last_paint_ms
            self._scroll_dbg_last_paint_ms = now_ms

        painter = QtGui.QPainter(self)
        w, h = self.width(), self.height()

        # Rolled-up hit strip must stay fully invisible (no bg / content bleed).
        if getattr(self, "_rolled_up", False):
            painter.setCompositionMode(QtGui.QPainter.CompositionMode_Source)
            painter.fillRect(self.rect(), QtCore.Qt.transparent)
            painter.end()
            self._finish_paint_profile(_paint_t0, paint_dt)
            return

        # Scoring alert overlays the whole bar
        if self._current_alert is not None:
            now = self._elapsed.nsecsElapsed() / 1_000_000.0
            phase_elapsed = now - self._alert_phase_start
            self._render_scoring_alert(
                painter, self._alert_phase, phase_elapsed, dpr=self.dpr,
            )
            painter.end()
            self._finish_paint_profile(_paint_t0, paint_dt)
            return

        # Cached LED / solid background (avoid per-frame line loops)
        opacity = int(self.settings.get("background_opacity", 230))
        led = bool(self.settings.get("led_background", True))
        bg_key = (led, opacity, w, h, VERSION)
        if self._cached_bg_key != bg_key or self.cached_background is None:
            self.cached_background = QtGui.QPixmap(w, h)
            self.cached_background.fill(QtCore.Qt.transparent)
            bg = QtGui.QPainter(self.cached_background)
            bg.fillRect(0, 0, w, h, QtGui.QColor(0, 0, 0, opacity))
            if led:
                bg.setPen(QtGui.QColor(20, 40, 20, 80))
                for y in range(0, h, 3):
                    bg.drawLine(0, y, w, y)
            bg.setPen(QtGui.QColor(80, 80, 80, 120))
            bg.setFont(self.tiny_font)
            bg.drawText(6, h - 4, f"NFL-TCKR {VERSION}")
            bg.end()
            self._cached_bg_key = bg_key
        painter.drawPixmap(0, 0, self.cached_background)

        if self._intro_hold:
            self._draw_intro_title(painter, w, h)
            painter.end()
            self._finish_paint_profile(_paint_t0, paint_dt)
            return

        # Scroll content (scores/logos/names) — content_opacity like MLB-TCKR
        if self._scroll_entries and self._strip_w > 0:
            content_alpha = max(0, min(255, int(self.settings.get("content_opacity", 255)))) / 255.0
            painter.setOpacity(content_alpha)
            _smooth = self.dpr < 2.0
            if _smooth:
                painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, True)
            offset = self.scroll_offset
            period = self._strip_w
            gap = self._card_gap
            view_w = w
            pulse_a = _red_zone_pulse_alpha()
            metas = self._scroll_entry_meta
            for lap in (0.0, period):
                x = lap - offset
                for i, (img, cw) in enumerate(self._scroll_entries):
                    if x + cw > 0 and x < view_w:
                        painter.drawImage(QtCore.QRectF(x, 0, cw, h), img)
                        side = _scroll_pulse_side(metas, i)
                        if side:
                            painter.save()
                            painter.setOpacity(content_alpha * pulse_a)
                            _stamp_rz_pulse(painter, img, x, 0, cw, h)
                            painter.restore()
                    x += cw + gap
                    if x >= view_w:
                        break
            if _smooth:
                painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, False)
            painter.setOpacity(1.0)

        painter.end()
        self._finish_paint_profile(_paint_t0, paint_dt)

    def _reset_ticker_scroll(self):
        """Start the strip over, first card just off the right edge."""
        self._intro_hold = False
        intro = getattr(self, "_intro_timer", None)
        if intro is not None and intro.isActive():
            intro.stop()
        self.scroll_offset = -float(max(1, self.width()))
        self._scroll_primed = bool(self._scroll_entries and self._strip_w > 0)
        self.update()
        self._repaint_mirrors(vsync=False)

    def _replay_last_scoring_alert(self):
        """Play the most recent scoring banner again, and the TD clip when enabled."""
        last = getattr(self, "_last_scoring_alert", None)
        if not last:
            return
        self._current_alert = dict(last)
        self._alert_layers = {}
        self._alert_phase = "in"
        self._alert_phase_start = self._elapsed.nsecsElapsed() / 1_000_000.0
        if not self._alert_timer.isActive():
            self._alert_timer.start(self._scroll_timer_interval_ms)
        nick = (last.get("td_nick") or "").strip()
        if nick and bool(self.settings.get("play_td_music", False)):
            self._play_td_music(nick)
        self.update()
        self._repaint_mirrors(vsync=False)

    def keyPressEvent(self, event):
        key = event.key()
        speed_key = key in (
            QtCore.Qt.Key_Plus,
            QtCore.Qt.Key_Minus,
            QtCore.Qt.Key_Equal,
        )
        if event.isAutoRepeat() and not speed_key:
            return
        if key in (QtCore.Qt.Key_P, QtCore.Qt.Key_Space):
            self.toggle_pause()
        elif key == QtCore.Qt.Key_T:
            self._reset_ticker_scroll()
        elif key == QtCore.Qt.Key_R:
            self._replay_last_scoring_alert()
        elif key == QtCore.Qt.Key_F:
            self._toggle_follow_team()
        elif key == QtCore.Qt.Key_L:
            self._jump_to_leaders()
        elif key == QtCore.Qt.Key_G:
            self._toggle_session_postgame()
        elif key == QtCore.Qt.Key_H:
            self._toggle_manual_hide()
        elif key == QtCore.Qt.Key_A:
            self._cycle_td_music_test()
            event.accept()
            return
        elif key == QtCore.Qt.Key_Plus or (
            key == QtCore.Qt.Key_Equal
            and event.modifiers() & QtCore.Qt.ShiftModifier
        ):
            self._bump_speed(1)
        elif key == QtCore.Qt.Key_Minus:
            self._bump_speed(-1)
        elif key == QtCore.Qt.Key_S:
            self.open_settings()
        elif key == QtCore.Qt.Key_Q:
            QtWidgets.QApplication.quit()
        else:
            super().keyPressEvent(event)

    def enterEvent(self, event):
        self._on_bar_enter(self)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._on_bar_leave(self)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        self._on_bar_click(self, event)
        super().mousePressEvent(event)

    def _on_bar_enter(self, bar):
        if getattr(self, "_rolled_up", False):
            if not self._roll_hover_timer.isActive():
                self._roll_hover_timer.start(AUTO_HIDE_HOVER_MS)
            return
        if not self._key_paused:
            self.paused = True

    def _on_bar_leave(self, bar):
        if getattr(self, "_rolled_up", False):
            self._roll_hover_timer.stop()
            return
        self.paused = self._key_paused

    def _on_roll_hover_elapsed(self):
        if not getattr(self, "_rolled_up", False):
            return
        # Still under the cursor?
        bar = QtWidgets.QApplication.widgetAt(QtGui.QCursor.pos())
        if bar is not self and bar not in (getattr(self, "_mirrors", None) or []):
            return
        self._manual_hide = False
        self._suppress_auto_hide = True
        self._set_rolled_up(False)
        print("[NFL-TCKR] ticker shown (hover)")

    def _has_game_cards(self):
        return any(kind == "game" for _k, kind, _g, _s in _host_strip_jobs(self))

    def _maybe_auto_hide_empty(self):
        # Manual H hide wins until H or hover restores.
        if getattr(self, "_manual_hide", False):
            if not getattr(self, "_rolled_up", False):
                self._set_rolled_up(True)
            return
        if not bool(self.settings.get("auto_hide_empty", True)):
            self._suppress_auto_hide = False
            if getattr(self, "_rolled_up", False):
                self._set_rolled_up(False)
            return
        if self._has_game_cards():
            self._suppress_auto_hide = False
            if getattr(self, "_rolled_up", False):
                self._set_rolled_up(False)
            return
        if getattr(self, "_suppress_auto_hide", False):
            return
        if not getattr(self, "_rolled_up", False):
            self._set_rolled_up(True)

    def _visible_bar_height(self):
        if getattr(self, "_rolled_up", False):
            return AUTO_HIDE_HIT_PX
        return int(
            getattr(self, "_full_ticker_height", None)
            or self.settings.get("ticker_height", 64)
        )

    def _set_rolled_up(self, rolled):
        rolled = bool(rolled)
        if getattr(self, "_rolled_up", False) == rolled:
            return
        self._rolled_up = rolled
        self._roll_hover_timer.stop()
        if rolled:
            self._full_ticker_height = int(self.settings.get("ticker_height", 64))
            self.paused = True
        else:
            if not self._key_paused:
                self.paused = False
        # Keep paint height full; only the window chrome shrinks to the hit strip.
        self.ticker_height = int(self._full_ticker_height)
        win_h = self._visible_bar_height()
        screen = getattr(self, "_screen", None) or QtWidgets.QApplication.primaryScreen()
        if screen is not None:
            geo = screen.geometry()
            self.setGeometry(geo.x(), geo.y(), geo.width(), win_h)
        for mirror in list(getattr(self, "_mirrors", []) or []):
            try:
                mirror.ticker_height = self.ticker_height
                mscreen = getattr(mirror, "_screen", None)
                if mscreen is not None:
                    mgeo = mscreen.geometry()
                    mirror.setGeometry(mgeo.x(), mgeo.y(), mgeo.width(), win_h)
            except Exception:
                pass
        if self.settings.get("docked", True):
            QtCore.QTimer.singleShot(0, self._sync_appbar_below_top_docks)
            for mirror in list(getattr(self, "_mirrors", []) or []):
                try:
                    QtCore.QTimer.singleShot(0, mirror._sync_appbar_below_top_docks)
                except Exception:
                    pass
        self.update()
        self._repaint_mirrors(vsync=False)
        print(f"[NFL-TCKR] bar {'rolled up' if rolled else 'restored'} ({win_h}px)")

    def _scroll_entry_index_at(self, bar, local_x):
        """Map a bar-local x to a scroll entry index, or None."""
        entries = getattr(self, "_scroll_entries", None) or []
        if not entries or self._strip_w <= 0:
            return None
        if hasattr(bar, "effective_scroll_offset"):
            offset = float(bar.effective_scroll_offset())
        else:
            offset = float(self.scroll_offset)
        period = float(self._strip_w)
        gap = float(self._card_gap or 0)
        pos = (float(local_x) + offset) % period
        if pos < 0:
            pos += period
        x = 0.0
        for i, (_img, w) in enumerate(entries):
            if x <= pos < x + float(w):
                return i
            x += float(w) + gap
        return None

    def _on_bar_click(self, bar, event):
        if event.button() != QtCore.Qt.LeftButton:
            return
        if getattr(self, "_rolled_up", False):
            return
        if self._current_alert is not None:
            return
        idx = self._scroll_entry_index_at(bar, event.x())
        if idx is None:
            return
        metas = getattr(self, "_scroll_entry_meta", None) or []
        if idx < 0 or idx >= len(metas):
            return
        meta = metas[idx] or {}
        gid = str(meta.get("game_id") or "").strip()
        kind = meta.get("kind")
        if not gid or kind not in ("game", "post", "standings"):
            return
        if kind == "standings" and not gid:
            return
        url = ESPN_GAMECAST.format(game_id=gid)
        ok = QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))
        if not ok:
            print(f"[NFL-TCKR] open gamecast failed: {url}")
        else:
            _dbg(f"opened gamecast {url}")

    def showEvent(self, event):
        super().showEvent(event)
        self._show_mirrors()
        # AppBar needs a valid, visible HWND — defer until the window is realized.
        if not getattr(self, "_appbar_init_done", False):
            self._appbar_init_done = True
            if self.settings.get("docked", True):
                # 0 ms is often too early (client rect / HWND style not final).
                QtCore.QTimer.singleShot(100, self.setup_appbar)
                # Retry once if the first attempt could not register.
                QtCore.QTimer.singleShot(500, self._ensure_appbar_registered)
                # Another dock often reserves the top after our first register.
                QtCore.QTimer.singleShot(700, self._sync_appbar_below_top_docks)
                QtCore.QTimer.singleShot(1800, self._sync_appbar_below_top_docks)
            else:
                # Floating mode: keep Qt.Tool / TOOLWINDOW (tray only, no taskbar).
                QtCore.QTimer.singleShot(
                    0, lambda: self._hide_hwnd_from_taskbar(int(self.winId()))
                )
            if not self._fullscreen_timer.isActive():
                self._fullscreen_timer.start()

    def _ensure_appbar_registered(self):
        """Second-chance AppBar setup if the deferred first call did not stick."""
        if not self.settings.get("docked", True):
            return
        if getattr(self, "_appbar_registered", False):
            return
        if getattr(self, "_appbar_passive_dock", False):
            return
        print("[AppBar] Not registered yet — retrying setup_appbar")
        self.setup_appbar()

    def closeEvent(self, event):
        try:
            self._stop_td_music()
        except Exception:
            pass
        try:
            if hasattr(self, "_vblank_driver") and self._vblank_driver.isRunning():
                self._vblank_driver.stop()
                self._vblank_driver.wait(500)
        except Exception:
            pass
        for thread in list(getattr(self, "_slate_threads", [])):
            thread.wait(200)
        if hasattr(self, "scroll_timer") and self.scroll_timer.isActive():
            self.scroll_timer.stop()
        if hasattr(self, "_fullscreen_timer"):
            self._fullscreen_timer.stop()
        self._destroy_mirrors()
        self.remove_appbar()
        event.accept()

    def nativeEvent(self, eventType, message):
        """Handle AppBar notifications (e.g. sister TCKR registering above us)."""
        if sys.platform == "win32":
            et = eventType
            if isinstance(et, bytes):
                et = et.decode("ascii", errors="ignore")
            if et == "windows_generic_MSG":
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_APPBAR and msg.wParam == ABN_POSCHANGED:
                    if getattr(self, "_appbar_registered", False) and not getattr(
                        self, "_appbar_passive_dock", False
                    ):
                        QtCore.QTimer.singleShot(
                            0,
                            lambda: self._refresh_appbar_geometry(
                                notify_work_area=False, reason="ABN_POSCHANGED"
                            ),
                        )
                    return True, 0
        return super().nativeEvent(eventType, message)

    # ------------------------------------------------------------------
    # AppBar / fullscreen (ported from MLB-TCKR, lean sister coordination)
    # ------------------------------------------------------------------
    def _is_primary_monitor_handle(self, hmonitor):
        if sys.platform != "win32" or not hmonitor:
            return True

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint32),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", ctypes.c_uint32),
            ]

        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        ctypes.windll.user32.GetMonitorInfoW(hmonitor, ctypes.byref(mi))
        return bool(mi.dwFlags & 0x00000001)  # MONITORINFOF_PRIMARY

    def _is_sister_ticker_hwnd(self, hwnd):
        """True for our bar or another *-TCKR / TCKR sister AppBar."""
        if sys.platform != "win32" or not hwnd:
            return False
        if hwnd == int(self.winId()):
            return True
        user32 = ctypes.windll.user32
        title_buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, title_buf, 256)
        title = title_buf.value.strip()
        if title in ("TCKR", "MLB-TCKR", "NFL-TCKR") or title.endswith("-TCKR"):
            return True
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value:
            kernel32 = ctypes.windll.kernel32
            hproc = kernel32.OpenProcess(0x1000, False, pid.value)
            if hproc:
                buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.c_ulong(1024)
                kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size))
                kernel32.CloseHandle(hproc)
                exe = os.path.basename(buf.value).lower()
                if exe in ("tckr.exe", "mlb-tckr.exe", "nfl-tckr.exe"):
                    return True
        return False

    def _other_sister_visible_on_monitor(self):
        """True while another sister ticker window is visible on our monitor."""
        if sys.platform != "win32":
            return False
        user32 = ctypes.windll.user32
        hmonitor = getattr(self, "_appbar_hmonitor", None)
        if not hmonitor:
            hmonitor = user32.MonitorFromWindow(int(self.winId()), 0x00000002)
        our_hwnd = int(self.winId())
        found = False
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _enum_cb(hwnd, _lp):
            nonlocal found
            if found:
                return True
            if hwnd == our_hwnd or not user32.IsWindowVisible(hwnd):
                return True
            if not self._is_sister_ticker_hwnd(hwnd):
                return True
            if user32.MonitorFromWindow(hwnd, 0x00000002) != hmonitor:
                return True
            found = True
            return True

        user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
        return found

    def _promote_passive_dock_to_appbar(self):
        """Claim the top AppBar slot after a sister ticker exits."""
        if not getattr(self, "_appbar_passive_dock", False):
            return
        print("[AppBar] Sister ticker exited — claiming top AppBar slot")
        self._appbar_passive_dock = False
        self._appbar_stack_top_phys = 0
        self._appbar_reserved_phys = None
        self._sister_gone_streak = 0
        self._force_shell_appbar = True
        if getattr(self, "_appbar_on_primary", True):
            ctypes.windll.user32.SystemParametersInfoW(0x002F, 0, None, 0)
        self.setup_appbar()
        self._force_shell_appbar = False

    def _check_sister_appbar_layout(self):
        """Promote from passive dock only when the strip above us is gone."""
        if sys.platform != "win32":
            return
        if not self.settings.get("docked", True):
            return
        if not getattr(self, "_appbar_passive_dock", False):
            return
        user32 = ctypes.windll.user32
        hwnd = int(self.winId())
        if not hwnd:
            return

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint32),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", ctypes.c_uint32),
            ]

        hmonitor = user32.MonitorFromWindow(hwnd, 0x00000002)
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(mi)):
            return
        foreign = int(getattr(self, "_appbar_stack_top_phys", 0) or 0)
        if foreign <= 0:
            self._promote_passive_dock_to_appbar()
            return
        if self._other_sister_visible_on_monitor():
            self._sister_gone_streak = 0
            self._park_window_at_reserved()
            return
        if self._window_occupies_top_inset(hmonitor, mi.rcMonitor.top, foreign):
            self._sister_gone_streak = 0
            self._park_window_at_reserved()
            return
        streak = getattr(self, "_sister_gone_streak", 0) + 1
        self._sister_gone_streak = streak
        if streak >= 2:
            self._promote_passive_dock_to_appbar()

    def _window_occupies_top_inset(self, hmonitor, phys_y, inset_h):
        """True if some other visible window still sits in the reserved top strip."""
        if inset_h <= 0:
            return False
        user32 = ctypes.windll.user32
        our = int(self.winId())
        found = False
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _enum_cb(hwnd, _lp):
            nonlocal found
            if found or hwnd == our or not user32.IsWindowVisible(hwnd):
                return True
            if user32.MonitorFromWindow(hwnd, 0x00000002) != hmonitor:
                return True
            rc = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                return True
            if rc.bottom <= phys_y or rc.top >= phys_y + inset_h:
                return True
            found = True
            return True

        user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
        return found

    def _bar_height_phys(self, hwnd, dpr):
        """Physical height of the strip we must keep clear.

        Uses whichever of the client, the window, and the requested bar
        height is tallest so the work area is not shorter than the pixels
        on screen. Rolled-up empty slate uses the 2px hit strip only.
        """
        user32 = ctypes.windll.user32
        client = wintypes.RECT()
        window = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(client))
        user32.GetWindowRect(hwnd, ctypes.byref(window))
        client_h = int(client.bottom - client.top)
        window_h = int(window.bottom - window.top)
        # Mirrors borrow this method; roll-up state lives on the owner ticker.
        host = getattr(self, "owner", self)
        if getattr(host, "_rolled_up", False):
            logical = float(AUTO_HIDE_HIT_PX)
        else:
            logical = float(
                getattr(host, "_full_ticker_height", None)
                or getattr(self, "ticker_height", 64)
                or 64
            )
        requested = max(1, math.ceil(logical * float(dpr or 1.0)))
        return max(client_h, window_h, requested, 1)

    def _top_dock_inset_phys(self):
        """Physical pixels from the monitor top down to the bottom of other docks.

        A short, wide window in the top band counts even when it is not a
        shell AppBar. Windows already sitting below this bar do not count, or
        two bars would chase each other down the screen.

        rcWork is intentionally ignored. That inset still contains our own
        strip after Apply and after quit, and treating it as a foreign dock
        parked the next bar under an empty gap.
        """
        if sys.platform != "win32":
            return 0
        user32 = ctypes.windll.user32
        our = int(self.winId())
        if not our:
            return 0

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint32),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", ctypes.c_uint32),
            ]

        hmonitor = user32.MonitorFromWindow(our, 0x00000002)
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(mi)):
            return 0
        phys_y = int(mi.rcMonitor.top)
        mon_h = int(mi.rcMonitor.bottom - mi.rcMonitor.top)
        mon_w = int(mi.rcMonitor.right - mi.rcMonitor.left)
        if mon_h <= 0 or mon_w <= 0:
            return 0
        max_bar_h = max(160, int(mon_h * 0.22))
        min_w = int(mon_w * 0.45)
        our_rc = wintypes.RECT()
        user32.GetWindowRect(our, ctypes.byref(our_rc))
        our_top = int(our_rc.top)
        our_bottom = int(our_rc.bottom)
        inset = 0

        dwm_cloaked = None
        try:
            dwm_cloaked = ctypes.windll.dwmapi.DwmGetWindowAttribute
        except Exception:
            dwm_cloaked = None

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _enum_cb(hwnd, _lp):
            nonlocal inset
            hwnd = int(hwnd)
            if hwnd == our or not user32.IsWindowVisible(hwnd):
                return True
            if user32.IsIconic(hwnd):
                return True
            if dwm_cloaked is not None:
                cloaked = ctypes.c_int(0)
                if dwm_cloaked(hwnd, 14, ctypes.byref(cloaked), 4) == 0 and cloaked.value:
                    return True
            if user32.MonitorFromWindow(hwnd, 0x00000002) != hmonitor:
                return True
            rc = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                return True
            height = int(rc.bottom - rc.top)
            if height <= 4 or height > max_bar_h:
                return True
            overlap_w = min(int(rc.right), int(mi.rcMonitor.right)) - max(
                int(rc.left), int(mi.rcMonitor.left)
            )
            if overlap_w < min_w:
                return True
            their_top = int(rc.top)
            their_bottom = int(rc.bottom)
            # Already stacked under us. Following them walks the bar downward.
            if their_top >= our_bottom - 2:
                return True
            if their_top > phys_y + max_bar_h:
                return True
            # Same edge as an older sister: they keep the slot. Both yielding
            # would swap places on every pass.
            overlaps = their_bottom > our_top + 2 and their_top >= our_top - 2
            if overlaps and self._is_sister_ticker_hwnd(hwnd) and our < hwnd:
                return True
            inset = max(inset, their_bottom - phys_y)
            return True

        user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
        return int(max(0, inset))

    def _sync_appbar_below_top_docks(self):
        """Move this bar down when another top dock appears after we registered."""
        if sys.platform != "win32":
            return
        if not self.settings.get("docked", True):
            return
        if not getattr(self, "_appbar_registered", False):
            return
        self._refresh_appbar_geometry(notify_work_area=False, reason="top-dock")

    def _park_window_at_reserved(self):
        if sys.platform != "win32":
            return
        reserved = getattr(self, "_appbar_reserved_phys", None)
        hwnd = int(self.winId()) if self.winId() else 0
        if not reserved or not hwnd:
            return
        user32 = ctypes.windll.user32
        wr = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(wr))
        want_x, want_y = int(reserved[0]), int(reserved[1])
        want_w = int(reserved[2] - reserved[0])
        want_h = int(reserved[3] - reserved[1])
        if wr.left == want_x and wr.top == want_y and wr.right - wr.left == want_w:
            return
        self._parking_appbar_window = True
        try:
            user32.SetWindowPos(
                hwnd, 0, want_x, want_y, want_w, want_h, 0x0004 | 0x0010
            )
        finally:
            self._parking_appbar_window = False

    def moveEvent(self, event):
        super().moveEvent(event)
        if getattr(self, "_parking_appbar_window", False):
            return
        if not self.settings.get("docked", True):
            return
        if getattr(self, "_appbar_reserved_phys", None):
            self._park_window_at_reserved()

    def _work_area_notify_allowed(self):
        return getattr(self, "_appbar_stack_top_phys", 0) == 0

    def _prepare_hwnd_for_appbar(self, hwnd):
        """Briefly drop WS_EX_TOOLWINDOW so Explorer includes this bar in rcWork.

        Qt.Tool sets TOOLWINDOW (no taskbar button). Explorer often ignores those
        HWNDs when computing rcWork, so other windows open underneath the ticker.
        After AppBar SETPOS we restore TOOLWINDOW via ``_hide_hwnd_from_taskbar``
        so the bar lives in the tray only — not on the taskbar.
        """
        if sys.platform != "win32" or not hwnd:
            return
        GWL_EXSTYLE = -20
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_APPWINDOW = 0x00040000
        user32 = ctypes.windll.user32
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        new_style = (style & ~WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW
        if new_style != style:
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
            # Style changes on a live HWND need a frame nudge.
            user32.SetWindowPos(
                hwnd, 0, 0, 0, 0, 0,
                0x0001 | 0x0002 | 0x0004 | 0x0020,  # NOMOVE NOSIZE NOZORDER FRAMECHANGED
            )
            print("[AppBar] Cleared WS_EX_TOOLWINDOW so Explorer reserves this strip")

    def _hide_hwnd_from_taskbar(self, hwnd):
        """Restore TOOLWINDOW / clear APPWINDOW so the HWND has no taskbar button."""
        if sys.platform != "win32" or not hwnd:
            return
        GWL_EXSTYLE = -20
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_APPWINDOW = 0x00040000
        user32 = ctypes.windll.user32
        style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
        new_style = (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        if new_style == style:
            return
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
        user32.SetWindowPos(
            hwnd, 0, 0, 0, 0, 0,
            0x0001 | 0x0002 | 0x0004 | 0x0020,  # NOMOVE NOSIZE NOZORDER FRAMECHANGED
        )

    def _notify_same_monitor_work_area_change(self):
        """Tell same-monitor windows to refresh work-area (no HWND_BROADCAST)."""
        if sys.platform != "win32":
            return
        hmonitor = getattr(self, "_appbar_hmonitor", None)
        if not hmonitor:
            return
        user32 = ctypes.windll.user32
        WM_SETTINGCHANGE = 0x001A
        SPI_SETWORKAREA = 0x002F
        # Do not call SPI_SETWORKAREA with a NULL rect. Explorer rebuilds rcWork
        # from AppBars it recognizes and can drop this ticker (Qt Tool HWND).
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _enum_cb(hwnd, _lp):
            if self._is_sister_ticker_hwnd(hwnd):
                return True
            if not user32.IsWindow(hwnd):
                return True
            if user32.MonitorFromWindow(hwnd, 0x00000002) != hmonitor:
                return True
            user32.PostMessageW(hwnd, WM_SETTINGCHANGE, SPI_SETWORKAREA, 0)
            return True

        user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)

    def _force_work_area_below_strip(self, hmonitor, strip_bottom_phys):
        """If ABM_SETPOS did not shrink the work area, set it explicitly.

        Preserves left/right/bottom from the current work rect (taskbar, etc.)
        and only pushes the top edge down to clear our reserved strip.
        """
        if sys.platform != "win32" or not hmonitor:
            return False

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint32),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", ctypes.c_uint32),
            ]

        user32 = ctypes.windll.user32
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(mi)):
            print("[AppBar] GetMonitorInfoW failed — cannot force work area")
            return False
        need = int(strip_bottom_phys)
        # Equal (within a pixel or two): nothing to do. A larger rcWork.top is a
        # stale reservation from our own previous strip — pull it back up.
        # A smaller one means the shell never cleared our bar — push it down.
        if abs(int(mi.rcWork.top) - need) <= 2:
            return False
        rect = wintypes.RECT()
        rect.left = mi.rcWork.left
        rect.top = need
        rect.right = mi.rcWork.right
        rect.bottom = mi.rcWork.bottom
        if rect.top >= rect.bottom or rect.top < int(mi.rcMonitor.top):
            return False
        SPIF_UPDATEINIFILE = 0x01
        SPIF_SENDCHANGE = 0x02
        ok = user32.SystemParametersInfoW(
            0x002F, 0, ctypes.byref(rect), SPIF_UPDATEINIFILE | SPIF_SENDCHANGE
        )
        if ok:
            verb = "up" if int(mi.rcWork.top) > need else "down"
            print(
                f"[AppBar] Work area pulled {verb} to top={rect.top} "
                f"(was {mi.rcWork.top})"
            )
        else:
            print(
                f"[AppBar] SPI_SETWORKAREA FAILED err={ctypes.GetLastError()} "
                f"wanted top={rect.top} (was {mi.rcWork.top})"
            )
        return bool(ok)

    def _schedule_workarea_rebroadcasts(self):
        """Re-notify same-monitor windows after AppBar registration settles."""
        self._workarea_broadcast_gen = getattr(self, "_workarea_broadcast_gen", 0) + 1
        gen = self._workarea_broadcast_gen

        def _rebroadcast():
            if gen != getattr(self, "_workarea_broadcast_gen", 0):
                return
            if not getattr(self, "_appbar_registered", False):
                return
            hmonitor = getattr(self, "_appbar_hmonitor", None)
            bottom = self._window_bottom_phys()
            reserved = getattr(self, "_appbar_reserved_phys", None)
            if bottom is None and reserved:
                bottom = int(reserved[3])
            if hmonitor and bottom is not None:
                self._force_work_area_below_strip(hmonitor, bottom)
            self._notify_same_monitor_work_area_change()

        QtCore.QTimer.singleShot(1000, _rebroadcast)
        QtCore.QTimer.singleShot(3000, _rebroadcast)

    def _window_bottom_phys(self):
        if sys.platform != "win32":
            return None
        hwnd = int(self.winId()) if self.winId() else 0
        if not hwnd:
            return None
        wr = wintypes.RECT()
        if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(wr)):
            return None
        return int(wr.bottom)

    @_gui_timed("appbar-geometry", min_ms=3.0)
    def _refresh_appbar_geometry(self, notify_work_area=False, reason=""):
        if sys.platform != "win32":
            return
        if not getattr(self, "_appbar_registered", False):
            return

        shell32 = ctypes.windll.shell32
        user32 = ctypes.windll.user32
        hwnd = int(self.winId())
        screen = getattr(self, "_target_screen", QtWidgets.QApplication.primaryScreen())
        dpr = float(screen.devicePixelRatio()) if screen else 1.0

        phys_height = self._bar_height_phys(hwnd, dpr)

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint32),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", ctypes.c_uint32),
            ]

        hmonitor = user32.MonitorFromWindow(hwnd, 0x00000002)
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        user32.GetMonitorInfoW(hmonitor, ctypes.byref(mi))

        phys_x = mi.rcMonitor.left
        phys_y = mi.rcMonitor.top
        phys_width = mi.rcMonitor.right - mi.rcMonitor.left
        # Window docks first, then QUERYPOS for shell AppBars (taskbar).
        # Propose the monitor edge so QUERYPOS does not stack us a second
        # time under a slot we already occupy.
        foreign = int(self._top_dock_inset_phys())
        # rcWork includes this bar once we are docked. Only the part below
        # our strip and below any other dock is an empty gap left by a
        # previous run.
        occupied = foreign
        reserved_now = getattr(self, "_appbar_reserved_phys", None)
        if reserved_now:
            occupied = max(occupied, int(reserved_now[3] - phys_y))
        else:
            wr_now = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(wr_now)):
                occupied = max(occupied, int(wr_now.bottom - phys_y))
        work_gap = max(0, int(mi.rcWork.top - phys_y))
        if work_gap > occupied + 2:
            print(
                f"[AppBar] Ignoring {work_gap - occupied}px empty work-area gap "
                f"(rcWork inset {work_gap}px, docks {foreign}px)"
            )

        abd = APPBARDATA()
        abd.cbSize = ctypes.sizeof(APPBARDATA)
        abd.hWnd = hwnd
        abd.uCallbackMessage = WM_APPBAR
        abd.uEdge = ABE_TOP
        abd.rc.left = phys_x
        abd.rc.top = phys_y
        abd.rc.right = phys_x + phys_width
        abd.rc.bottom = phys_y + phys_height

        shell32.SHAppBarMessage(ABM_QUERYPOS, ctypes.byref(abd))
        shell_top = int(abd.rc.top)
        if shell_top < phys_y:
            shell_top = phys_y
        desired_top = max(shell_top, phys_y + foreign)
        abd.rc.top = desired_top
        abd.rc.bottom = desired_top + phys_height

        new_reserved = (
            int(abd.rc.left),
            int(abd.rc.top),
            int(abd.rc.right),
            int(abd.rc.bottom),
        )
        old_reserved = getattr(self, "_appbar_reserved_phys", None)
        from_shell = reason == "ABN_POSCHANGED"
        if (
            old_reserved
            and new_reserved[1] < int(old_reserved[1]) - 2
            and not from_shell
        ):
            # Moving up into a gap that just opened. Confirm twice so a
            # one-pass miss of the dock above us does not cover it.
            self._dock_clear_streak = getattr(self, "_dock_clear_streak", 0) + 1
            if self._dock_clear_streak < 2:
                return
        self._dock_clear_streak = 0

        if old_reserved == new_reserved:
            wr = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(wr)) and abs(int(wr.top) - int(new_reserved[1])) > 2:
                self._park_window_at_reserved()
                user32.GetWindowRect(hwnd, ctypes.byref(wr))
            bottom = int(wr.bottom) if wr.bottom else int(new_reserved[3])
            self._force_work_area_below_strip(
                hmonitor, max(int(new_reserved[3]), bottom)
            )
            self._hide_hwnd_from_taskbar(hwnd)
            return

        self._appbar_stack_top_phys = int(abd.rc.top - phys_y)
        shell32.SHAppBarMessage(ABM_SETPOS, ctypes.byref(abd))
        self._appbar_reserved_phys = new_reserved
        self._appbar_hmonitor = hmonitor

        HWND_TOPMOST = -1
        self._parking_appbar_window = True
        try:
            user32.SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                int(abd.rc.left),
                int(abd.rc.top),
                int(abd.rc.right - abd.rc.left),
                int(abd.rc.bottom - abd.rc.top),
                0x0010,  # SWP_NOACTIVATE
            )
        finally:
            self._parking_appbar_window = False
        wr = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(wr))
        covered_bottom = max(int(abd.rc.bottom), int(wr.bottom))
        if int(wr.top) != int(abd.rc.top) or int(wr.bottom) < covered_bottom - 2:
            self._park_window_at_reserved()
            user32.GetWindowRect(hwnd, ctypes.byref(wr))
            covered_bottom = max(covered_bottom, int(wr.bottom))
        shell32.SHAppBarMessage(ABM_WINDOWPOSCHANGED, ctypes.byref(abd))
        shell32.SHAppBarMessage(ABM_ACTIVATE, ctypes.byref(abd))
        self._force_work_area_below_strip(hmonitor, covered_bottom)

        if notify_work_area:
            self._notify_same_monitor_work_area_change()

        self._hide_hwnd_from_taskbar(hwnd)
        tag = f" ({reason})" if reason else ""
        print(
            f"[AppBar] Refreshed position{tag} — "
            f"reserved phys=({abd.rc.left},{abd.rc.top},"
            f"{abd.rc.right},{covered_bottom}) "
            f"window=({wr.left},{wr.top},{wr.right},{wr.bottom})"
        )

    def _apply_passive_top_dock(
        self, hwnd, phys_x, phys_y, phys_width, phys_height, prior_top, hmonitor,
    ):
        """Sit below an existing top reservation without stealing that AppBar slot.

        Still shrinks the work area so other windows start below NFL-TCKR.
        """
        user32 = ctypes.windll.user32
        top_phys = int(phys_y + max(0, prior_top))
        self._appbar_passive_dock = True
        self._appbar_registered = False
        self._appbar_stack_top_phys = int(max(0, prior_top))
        self._appbar_reserved_phys = (
            int(phys_x),
            top_phys,
            int(phys_x + phys_width),
            top_phys + int(phys_height),
        )
        self._appbar_hmonitor = hmonitor
        self._appbar_on_primary = self._is_primary_monitor_handle(hmonitor)
        self._parking_appbar_window = True
        try:
            user32.SetWindowPos(
                hwnd,
                0,
                int(phys_x),
                top_phys,
                int(phys_width),
                int(phys_height),
                0x0004 | 0x0010,  # SWP_NOZORDER | SWP_NOACTIVATE
            )
        finally:
            self._parking_appbar_window = False
        self._force_work_area_below_strip(hmonitor, top_phys + phys_height)
        self._notify_same_monitor_work_area_change()
        self._hide_hwnd_from_taskbar(hwnd)
        wr = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(wr))
        print(
            f"[AppBar] Passive dock below {prior_top}px reservation — "
            f"window phys=({wr.left},{wr.top},{wr.right},{wr.bottom}), "
            f"work-area top target={top_phys + phys_height}"
        )

    def setup_appbar(self):
        """Register as Windows AppBar to reserve desktop space at the top.

        Always registers with the shell when docked. Position comes from other
        dock windows and ABM_QUERYPOS, not from the current work-area inset.
        That inset still contains our own strip after Apply and after quit.
        """
        if sys.platform != "win32":
            return
        if not self.settings.get("docked", True):
            print("[AppBar] docked=False — skipping reservation (floating mode)")
            return

        # Avoid double ABM_NEW if already registered
        if getattr(self, "_appbar_registered", False):
            self._refresh_appbar_geometry(notify_work_area=True, reason="setup_refresh")
            return

        shell32 = ctypes.windll.shell32
        user32 = ctypes.windll.user32
        hwnd = int(self.winId())
        if hwnd == 0:
            print("[AppBar] winId() is 0 — cannot register yet")
            return

        screen = getattr(self, "_target_screen", QtWidgets.QApplication.primaryScreen())
        dpr = float(screen.devicePixelRatio()) if screen else 1.0
        phys_height = self._bar_height_phys(hwnd, dpr)

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint32),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", ctypes.c_uint32),
            ]

        hmonitor = user32.MonitorFromWindow(hwnd, 0x00000002)
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(mi)):
            print("[AppBar] GetMonitorInfoW failed — cannot register")
            return

        self._appbar_passive_dock = False
        self._appbar_hmonitor = hmonitor
        self._appbar_on_primary = self._is_primary_monitor_handle(hmonitor)
        self._prepare_hwnd_for_appbar(hwnd)

        abd = APPBARDATA()
        abd.cbSize = ctypes.sizeof(APPBARDATA)
        abd.hWnd = hwnd
        abd.uCallbackMessage = WM_APPBAR
        abd.uEdge = ABE_TOP
        abd.rc.left = mi.rcMonitor.left
        abd.rc.top = mi.rcMonitor.top
        abd.rc.right = mi.rcMonitor.right
        abd.rc.bottom = mi.rcMonitor.top + phys_height

        new_result = shell32.SHAppBarMessage(ABM_NEW, ctypes.byref(abd))
        if not new_result:
            print(
                f"[AppBar] ABM_NEW failed (hwnd={hwnd}) — "
                f"desktop reservation unavailable"
            )
            return
        self._appbar_registered = True
        print(
            f"[AppBar] Registered — DPR={dpr}, phys height={phys_height}px, "
            f"monitor top={mi.rcMonitor.top}, rcWork.top={mi.rcWork.top}"
        )
        self._refresh_appbar_geometry(notify_work_area=True, reason="register")
        # AppBar needs APPWINDOW briefly; put TOOLWINDOW back so we stay tray-only.
        self._hide_hwnd_from_taskbar(hwnd)
        self._schedule_workarea_rebroadcasts()
        remember = getattr(self, "_maybe_persist_dock_screen", None)
        if remember is not None:
            remember(screen, None, True)

    def remove_appbar(self):
        """Unregister AppBar and release reserved desktop space."""
        if sys.platform != "win32":
            return
        was_registered = getattr(self, "_appbar_registered", False)
        was_passive = getattr(self, "_appbar_passive_dock", False)
        if not was_registered and not was_passive:
            return
        # Cancel delayed work-area writes from the run that is ending.
        self._workarea_broadcast_gen = getattr(self, "_workarea_broadcast_gen", 0) + 1
        hmonitor = getattr(self, "_appbar_hmonitor", None)
        hwnd = int(self.winId()) if self.winId() else 0
        if not hmonitor and hwnd:
            hmonitor = ctypes.windll.user32.MonitorFromWindow(hwnd, 0x00000002)
        # Docks that remain after we leave. Our own window is excluded, and
        # rcWork is not consulted — it is the reservation we are releasing.
        foreign = int(self._top_dock_inset_phys())
        self._appbar_registered = False
        self._appbar_passive_dock = False
        self._appbar_reserved_phys = None
        self._appbar_stack_top_phys = 0
        try:
            if was_registered:
                shell32 = ctypes.windll.shell32
                abd = APPBARDATA()
                abd.cbSize = ctypes.sizeof(APPBARDATA)
                abd.hWnd = int(self.winId())
                abd.uCallbackMessage = WM_APPBAR
                shell32.SHAppBarMessage(ABM_REMOVE, ctypes.byref(abd))
            if hmonitor:
                class _MONITORINFO(ctypes.Structure):
                    _fields_ = [
                        ("cbSize", ctypes.c_uint32),
                        ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT),
                        ("dwFlags", ctypes.c_uint32),
                    ]

                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if ctypes.windll.user32.GetMonitorInfoW(hmonitor, ctypes.byref(mi)):
                    # Explicit rect. SPI_SETWORKAREA(NULL) leaves the forced
                    # inset in the registry, so the next start docks under it.
                    self._force_work_area_below_strip(
                        hmonitor, int(mi.rcMonitor.top) + foreign
                    )
                self._appbar_hmonitor = hmonitor
                self._notify_same_monitor_work_area_change()
            print("[AppBar] Unregistered — desktop space released")
        except Exception as e:
            print(f"[AppBar] Warning: ABM_REMOVE failed: {e}")

    @_gui_timed("fullscreen-check", min_ms=3.0)
    def _check_fullscreen(self):
        """Hide ticker (opacity 0) when a fullscreen app owns our monitor."""
        if sys.platform != "win32":
            return
        self._check_sister_appbar_layout()
        # EnumWindows inside the app-bar sync can take 60ms and skip several
        # refreshes. The 2s fullscreen poll does not need that every pass.
        now = time.monotonic()
        if now - float(getattr(self, "_appbar_sync_at", 0.0) or 0.0) >= 15.0:
            self._appbar_sync_at = now
            self._sync_appbar_below_top_docks()
        try:
            user32 = ctypes.windll.user32
            fg_hwnd = user32.GetForegroundWindow()
            our_hwnd = int(self.winId())
            if fg_hwnd == 0 or fg_hwnd == our_hwnd:
                return

            class_buf = ctypes.create_unicode_buffer(512)
            user32.GetClassNameW(fg_hwnd, class_buf, 512)
            window_class = class_buf.value or ""
            if window_class in {
                "Progman",
                "WorkerW",
                "Shell_TrayWnd",
                "Shell_SecondaryTrayWnd",
            }:
                return

            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(pid))
            exe_name = ""
            if pid.value:
                kernel32 = ctypes.windll.kernel32
                hproc = kernel32.OpenProcess(0x1000, False, pid.value)
                if hproc:
                    exe_buf = ctypes.create_unicode_buffer(1024)
                    exe_size = ctypes.c_ulong(1024)
                    kernel32.QueryFullProcessImageNameW(
                        hproc, 0, exe_buf, ctypes.byref(exe_size)
                    )
                    kernel32.CloseHandle(hproc)
                    exe_name = os.path.basename(exe_buf.value).lower()

            if exe_name and exe_name in self._fullscreen_override_exes:
                return

            _SCREENSHOT_TOOLS = frozenset(
                {
                    "greenshot.exe",
                    "sharex.exe",
                    "snagit32.exe",
                    "snagit64.exe",
                    "snagiteditor.exe",
                    "screenpresso.exe",
                    "picpick.exe",
                    "lightshot.exe",
                    "gyazo.exe",
                    "hypersnap.exe",
                    "flameshot.exe",
                }
            )
            if exe_name and exe_name in _SCREENSHOT_TOOLS:
                return

            fg_rect = wintypes.RECT()
            user32.GetWindowRect(fg_hwnd, ctypes.byref(fg_rect))
            fw = fg_rect.right - fg_rect.left
            fh = fg_rect.bottom - fg_rect.top
            if fw <= 0 or fh <= 0:
                return

            class _MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", ctypes.c_uint32),
                    ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT),
                    ("dwFlags", ctypes.c_uint32),
                ]

            hmon = user32.MonitorFromWindow(fg_hwnd, 0x00000002)
            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            user32.GetMonitorInfoW(hmon, ctypes.byref(mi))
            mw = mi.rcMonitor.right - mi.rcMonitor.left
            mh = mi.rcMonitor.bottom - mi.rcMonitor.top

            style = user32.GetWindowLongW(fg_hwnd, -16)
            exstyle = user32.GetWindowLongW(fg_hwnd, -20)
            has_caption = bool(style & 0x00C00000)
            is_clickthru = bool(exstyle & 0x00000020)
            is_layered = bool(exstyle & 0x00080000)
            covers_monitor = fw >= mw and fh >= mh
            is_fullscreen = (
                covers_monitor
                and not has_caption
                and not is_clickthru
                and not is_layered
            )

            title_buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(fg_hwnd, title_buf, 512)
            window_title = title_buf.value or "(untitled)"

            our_hmon = user32.MonitorFromWindow(our_hwnd, 0x00000002)
            same_monitor = hmon == our_hmon
            effective_fullscreen = is_fullscreen and same_monitor

            if effective_fullscreen != self._ticker_hidden_for_fullscreen:
                print(
                    f"[TICKER] _check_fullscreen: '{window_title}' "
                    f"exe={exe_name or '?'} hwnd={fg_hwnd}"
                )
                print(
                    f"         window {fw}x{fh} vs monitor {mw}x{mh}, "
                    f"covers={covers_monitor}, caption={has_caption}, "
                    f"fullscreen={is_fullscreen}, same_monitor={same_monitor}"
                )

            if is_fullscreen and same_monitor and not self._ticker_hidden_for_fullscreen:
                self._ticker_hidden_for_fullscreen = True
                # Opacity (not hide) keeps AppBar registration / reserved strip stable.
                self.setWindowOpacity(0.0)
                print(
                    f"[TICKER] Full-screen app detected: '{window_title}' — ticker hidden"
                )
            elif (
                not is_fullscreen or not same_monitor
            ) and self._ticker_hidden_for_fullscreen:
                self._ticker_hidden_for_fullscreen = False
                self.setWindowOpacity(1.0)
                print("[TICKER] Full-screen app gone — ticker restored")
        except Exception as e:
            print(f"[TICKER] _check_fullscreen error: {e}")


# Borrow AppBar / fullscreen helpers onto TickerMirror (same HWND/monitor logic).
for _appbar_name in (
    "_ensure_appbar_registered",
    "_is_primary_monitor_handle",
    "_is_sister_ticker_hwnd",
    "_other_sister_visible_on_monitor",
    "_promote_passive_dock_to_appbar",
    "_check_sister_appbar_layout",
    "_window_occupies_top_inset",
    "_bar_height_phys",
    "_top_dock_inset_phys",
    "_sync_appbar_below_top_docks",
    "_park_window_at_reserved",
    "_work_area_notify_allowed",
    "_prepare_hwnd_for_appbar",
    "_hide_hwnd_from_taskbar",
    "_notify_same_monitor_work_area_change",
    "_force_work_area_below_strip",
    "_schedule_workarea_rebroadcasts",
    "_window_bottom_phys",
    "_refresh_appbar_geometry",
    "_apply_passive_top_dock",
    "setup_appbar",
    "remove_appbar",
    "_check_fullscreen",
):
    setattr(TickerMirror, _appbar_name, getattr(NFLTicker, _appbar_name))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    _ensure_appdata()
    apply_proxy_settings()
    # High-DPI
    QtWidgets.QApplication.setAttribute(QtCore.Qt.AA_EnableHighDpiScaling, True)
    QtWidgets.QApplication.setAttribute(QtCore.Qt.AA_UseHighDpiPixmaps, True)
    app = QtWidgets.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("NFL-TCKR")
    print(f"[NFL-TCKR] v{VERSION}", flush=True)
    register_all_font_files()
    print(
        f"[NFL-TCKR] DEBUG={'ON' if _NFL_DEBUG else 'OFF'} (env NFL_TCKR_DEBUG)",
        flush=True,
    )
    if _NFL_SCROLL_DEBUG:
        print(
            f"[NFL-TCKR] SCROLL_DEBUG=ON "
            f"(--debug={_cli_debug}; SCROLL_DEBUG={SCROLL_DEBUG}; "
            f"env NFL_TCKR_SCROLL_DEBUG={_env_scroll or 'unset'})",
            flush=True,
        )
        print("[SCROLL] profiler enabled", flush=True)
    else:
        print(
            "[NFL-TCKR] Scroll debug off — run with --debug "
            "(or NFL_TCKR_SCROLL_DEBUG=1)",
            flush=True,
        )
    if _cli_faststart:
        print("[NFL-TCKR] --faststart: skip title hold", flush=True)
    if _cli_test:
        print("[NFL-TCKR] -test: fake live slate (no ESPN)", flush=True)
    print(f"[NFL-TCKR] logos: {LOGO_DIR}", flush=True)
    app_icon = load_app_icon()
    if not app_icon.isNull():
        app.setWindowIcon(app_icon)
    print(
        f"[NFL-TCKR] app icon: {APP_ICON_PATH} "
        f"({'ok' if os.path.isfile(APP_ICON_PATH) else 'MISSING'})",
        flush=True,
    )
    print(
        f"[NFL-TCKR] football icon: {FOOTBALL_ICON_PATH} "
        f"({'ok' if os.path.isfile(FOOTBALL_ICON_PATH) else 'MISSING'})",
        flush=True,
    )
    print(
        f"[NFL-TCKR] loop logo: {NFL_COM_LOGO_PATH} "
        f"({'ok' if os.path.isfile(NFL_COM_LOGO_PATH) else 'MISSING'})",
        flush=True,
    )
    ticker = NFLTicker()
    app.aboutToQuit.connect(ticker._destroy_mirrors)
    app.aboutToQuit.connect(ticker.remove_appbar)
    app.aboutToQuit.connect(
        lambda: (
            ticker._vblank_driver.stop()
            if hasattr(ticker, "_vblank_driver")
            else None
        )
    )
    ticker.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
