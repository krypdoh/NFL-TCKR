# NFL-TCKR

Professional NFL live-score ticker for Windows — sibling to MLB-TCKR.

Displays a scrolling top-of-screen bar with team logos, colored names, W-L
records, scores, down & distance, last play, QB stats, ball-on field position,
and a possession football icon. Records stay beside the names for pregame,
live, and final cards and refresh when ESPN updates them after a game ends.

**Version:** 0.1.74  
**Data:** ESPN public site API ([Public-ESPN-API](https://github.com/pseudo-r/Public-ESPN-API))

---

## How to run

From the repo (or this folder), with the same Python env as MLB-TCKR:

```powershell
cd C:\Users\prc\Dropbox\github\MLB-TCKR\NFL-TCKR
python NFL-TCKR.py
```

Use `-test` (or `--test`) for a fake live slate with no ESPN calls — useful when
there are no real games: `python NFL-TCKR.py -test`.

Dependencies (already in the parent `requirements.txt`): `PyQt5`, `requests`.

### Desktop docking (Windows AppBar)

With **Docked** enabled (default), the ticker registers as a top-edge AppBar so the
desktop work area shrinks and other windows do not draw under it. If another dock
or a sister ticker already occupies the top, NFL stacks below that bar and reserves
through the bottom of its own strip. Quitting or applying settings releases the
strip. Fullscreen games/video hide the ticker (opacity); it returns when fullscreen
ends. Uncheck Docked in Settings for a floating always-on-top bar with no reservation.

### Multi-display

In **Settings → General**, choose **Display placement** and tick which monitors to use:

| Mode | Behavior |
|------|----------|
| **Single display** | One bar on the checked monitor (exactly one display) |
| **Clone on each selected** | Identical bars on every checked monitor (synced scroll) |
| **Continuous span across selected** | One left-to-right scroll path across the checked monitors |

Each selected monitor gets its own top strip (with AppBar docking when Docked is on).
Fullscreen hide is per monitor.

### Scroll smoothness debug

Scroll judder profiling is **OFF by default**. Enable with `--debug`:

```powershell
python NFL-TCKR.py --debug
```

Or set `$env:NFL_TCKR_SCROLL_DEBUG="1"` (`"0"` forces off even with `--debug`).

Console lines tagged `[SCROLL]`:
- **Summary (~1s):** `tick dt` / `paint dt` / `jitter` / `spikes` / `dx` / `offset` / `clock=VBlank|QTimer`
- **SPIKE:** tick or paint gap >1.5× expected
- **STRIP rebuild / skip:** pixmap recompose vs fingerprint skip

## Controls

| Action | How |
|--------|-----|
| Settings | Right-click tray / bar → Settings…, or press **S** |
| Refresh | Tray → Refresh |
| Pause / resume | **P** or **Space** (hover still pauses while the pointer is on the bar) |
| Start scroll over | **T** |
| Replay last scoring banner | **R** |
| Cycle Follow teams | **F** (centers next Follow game and pauses; **F** advances; **F**/**P** resumes) |
| Toggle post-game stats | **G** (this session only; does not save settings) |
| Hide / show ticker | **H** (roll up; hover top 2s or **H** again to restore) |
| Test TD music | **A** (full 8s + fade like a real TD; next press after it ends) |
| Jump to Leaders | **L** (no-op if Leaders are not showing) |
| Open ESPN gamecast | Left-click a game (or next-kickoff) card |
| Scroll speed | **+** faster, **−** slower |
| Quit | Tray → Quit, or press **Q** |

Settings are stored in `%APPDATA%\NFL-TCKR\NFL-TCKR.Settings.json`.

- **General:** speed, refresh, height, docked AppBar, display placement + monitor
  checkboxes, Follow Teams (multi-select), Follow-only scoring alerts, optional
  Windows score toasts, Play Team's TD Music (8s clip, fade 7–8s from
  `audio/td/`), standings when idle, auto-hide empty slate, background/content
  transparency, glow options, name display, filters, optional post-game
  PASS/RUSH/REC/SACKS/TACKLE leaders after each final (with a chosen post-game
  stats font)
- **Leaders:** weekly and season PASSING / RUSHING / RECEIVING league leaders
  (top 1–5 each). Show during live games, when no live games are running, or
  do not show — weekly and season are configured separately
- **Shortcuts:** keys that work while the ticker is focused
- **Team Colors:** per-team Primary / Secondary / Tertiary / Custom (names + scoring flash)

When no live games, division standings cards append (Follow divisions if any
Follow teams are set). Pregame cards flip kickoff day/time when not today and
rotate spread ↔ O/U. With no game cards, the bar rolls up to a 2px top strip;
hover there for 2 seconds to restore.

## Layout (live games)

```
[AWAY NAME] [logo] [score]  2nd & 4   [score] [logo] [HOME NAME]
 QB: …stats…              Ball on NYG 10              QB: …stats…
                          last play text…
                              🏈 under possessor
```

- **Team name display:** nickname / city+team / city / abbreviation (Settings)
- **QB rotation:** if a team has 2+ QBs with ≥4 pass attempts, stats toggle every 5s
- **Possession icon:** `images/football-icon.jpg`

## Assets

| Path | Purpose |
|------|---------|
| `NFL-TCKR.py` | Entry point |
| `logos/*.png` | Team logos |
| `images/football-icon.jpg` | Possession indicator |
| `audio/td/{Team}.mp3` | Per-team TD clips (played from 0:00) |
| `audio/All 2025 NFL Touchdown Songs.mp3` | Source mashup (re-split with `audio/split_td_clips.py`) |
| `audio/timestamps.txt` | Cut points for splitting the mashup |

Fonts reuse the parent repo’s `fonts/Ozone-xRRO.ttf` when available.
