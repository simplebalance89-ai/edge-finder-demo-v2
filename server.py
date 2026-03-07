from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from collections import deque
from datetime import datetime, timedelta, timezone
import os
import httpx
import traceback

app = FastAPI(title="Edge Finder Demo")

# ===== IN-MEMORY ERROR LOG =====
_error_log: deque = deque(maxlen=100)


class ClientError(BaseModel):
    message: str
    source: str = ""
    lineno: int = 0
    colno: int = 0
    stack: str = ""


def log_error(context: str, error: Exception, extra: dict = None):
    """Log an error to the in-memory error deque."""
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "context": context,
        "error": str(error),
        "type": type(error).__name__,
        "traceback": traceback.format_exc(),
    }
    if extra:
        entry["extra"] = extra
    _error_log.append(entry)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ===== SPORT DURATIONS (generous estimates) =====
SPORT_DURATIONS = {
    "nba": timedelta(hours=3),
    "nhl": timedelta(hours=3),
    "soccer": timedelta(hours=2, minutes=30),
    "mma": timedelta(hours=1),
    "boxing": timedelta(hours=1),
    "nfl": timedelta(hours=3, minutes=30),
    "cfb": timedelta(hours=3, minutes=30),
}

SHARPAPI_KEY = os.environ.get("SHARPAPI_KEY", "")
SHARPAPI_BASE = "https://api.sharpapi.com"

# ===== GAME STATUS HELPER =====
def _game_status(event_start_time: str, sport: str) -> str:
    """Compute game status from start time: pregame, live, or final."""
    now = datetime.now(timezone.utc)
    try:
        start = datetime.fromisoformat(event_start_time.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return "pregame"

    duration = SPORT_DURATIONS.get(sport, timedelta(hours=3))
    end_estimate = start + duration

    if now < start:
        return "pregame"
    elif now < end_estimate:
        return "live"
    else:
        return "final"


def _compute_slate_fields(games: list, sport: str) -> dict:
    """Compute slate-level status from individual game statuses."""
    now = datetime.now(timezone.utc)
    duration = SPORT_DURATIONS.get(sport, timedelta(hours=3))

    start_times = []
    statuses = {"pregame": 0, "live": 0, "final": 0}

    for g in games:
        status = g.get("status", "pregame")
        statuses[status] = statuses.get(status, 0) + 1
        est = g.get("event_start_time")
        if est:
            try:
                start_times.append(datetime.fromisoformat(est.replace("Z", "+00:00")))
            except (ValueError, AttributeError):
                pass

    all_started = statuses["pregame"] == 0 and len(games) > 0

    if statuses["pregame"] > 0:
        slate_status = "active"
    elif statuses["live"] > 0:
        slate_status = "in_progress"
    else:
        slate_status = "final"

    next_game_time = None
    last_game_end = None
    if start_times:
        future = [t for t in start_times if t > now]
        if future:
            next_game_time = min(future).isoformat()
        last_game_end = (max(start_times) + duration).isoformat()

    return {
        "slate_status": slate_status,
        "next_game_time": next_game_time,
        "last_game_end": last_game_end,
        "all_started": all_started,
        "counts": statuses,
    }


# ===== MOCK DATA (used when no SharpAPI key) =====
def _generate_mock_games(sport: str) -> list:
    """Generate demo games with realistic start times for lifecycle testing."""
    now = datetime.now(timezone.utc)
    templates = {
        "nba": [
            {"home": "Thunder", "away": "Mavericks", "spread": "-4.5", "total": "218.5", "ml_home": "-190", "ml_away": "+160", "offset_hours": 2},
            {"home": "Celtics", "away": "Grizzlies", "spread": "-8", "total": "224", "ml_home": "-350", "ml_away": "+280", "offset_hours": 3},
            {"home": "Nuggets", "away": "Lakers", "spread": "-6", "total": "226.5", "ml_home": "-240", "ml_away": "+200", "offset_hours": 5},
            {"home": "Warriors", "away": "Suns", "spread": "-2.5", "total": "230", "ml_home": "-140", "ml_away": "+120", "offset_hours": 6},
            {"home": "Kings", "away": "Pelicans", "spread": "-5.5", "total": "221", "ml_home": "-220", "ml_away": "+185", "offset_hours": -1},
        ],
        "nhl": [
            {"home": "Panthers", "away": "Rangers", "spread": "-1.5", "total": "5.5", "ml_home": "-145", "ml_away": "+125", "offset_hours": 1},
            {"home": "Oilers", "away": "Flames", "spread": "-1.5", "total": "6", "ml_home": "-160", "ml_away": "+135", "offset_hours": 4},
            {"home": "Bruins", "away": "Maple Leafs", "spread": "-1.5", "total": "5.5", "ml_home": "-130", "ml_away": "+110", "offset_hours": -2},
        ],
        "soccer": [
            {"home": "Arsenal", "away": "Chelsea", "spread": "-0.5", "total": "2.5", "ml_home": "-120", "ml_away": "+280", "offset_hours": 3},
            {"home": "Barcelona", "away": "Real Madrid", "spread": "-0.5", "total": "3", "ml_home": "-110", "ml_away": "+250", "offset_hours": 6},
        ],
        "mma": [
            {"home": "Fighter A", "away": "Fighter B", "spread": "", "total": "", "ml_home": "-180", "ml_away": "+155", "offset_hours": 5},
            {"home": "Fighter C", "away": "Fighter D", "spread": "", "total": "", "ml_home": "-250", "ml_away": "+210", "offset_hours": 6},
        ],
        "boxing": [
            {"home": "Boxer A", "away": "Boxer B", "spread": "", "total": "", "ml_home": "-300", "ml_away": "+240", "offset_hours": 7},
        ],
    }
    # NFL/CFB reuse NBA template structure
    if sport not in templates:
        sport_key = "nba"
    else:
        sport_key = sport

    games = []
    for t in templates.get(sport_key, templates["nba"]):
        start = now + timedelta(hours=t["offset_hours"])
        game = {
            "home_team": t["home"],
            "away_team": t["away"],
            "event_start_time": start.isoformat(),
            "spread": t.get("spread", ""),
            "total": t.get("total", ""),
            "ml_home": t.get("ml_home", ""),
            "ml_away": t.get("ml_away", ""),
        }
        game["status"] = _game_status(game["event_start_time"], sport)
        games.append(game)

    return games


# ===== API ENDPOINTS =====
@app.get("/api/odds/{sport}")
async def get_odds(sport: str):
    """Return games with status lifecycle fields."""
    sport = sport.lower()

    if SHARPAPI_KEY:
        # Live data from SharpAPI
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(
                    f"{SHARPAPI_BASE}/odds/{sport}",
                    headers={"x-api-key": SHARPAPI_KEY},
                )
                resp.raise_for_status()
                data = resp.json()
                games = data if isinstance(data, list) else data.get("games", data.get("events", []))
        except Exception as e:
            log_error("get_odds/sharpapi", e, {"sport": sport})
            games = _generate_mock_games(sport)
    else:
        games = _generate_mock_games(sport)

    # Inject status into each game
    for g in games:
        if "status" not in g:
            est = g.get("event_start_time", "")
            g["status"] = _game_status(est, sport)

    # Sort: live first, then pregame by time, then final
    status_order = {"live": 0, "pregame": 1, "final": 2}
    games.sort(key=lambda g: (
        status_order.get(g.get("status"), 1),
        g.get("event_start_time", ""),
    ))

    slate = _compute_slate_fields(games, sport)

    return {
        "sport": sport,
        "games": games,
        **slate,
    }


@app.get("/api/errors")
async def get_errors():
    """Return the last 100 errors (newest first)."""
    return {"errors": list(reversed(_error_log)), "count": len(_error_log)}


@app.post("/api/errors")
async def post_client_error(error: ClientError):
    """Receive a client-side error report."""
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "context": "client",
        "error": error.message,
        "type": "ClientError",
        "traceback": error.stack,
        "extra": {
            "source": error.source,
            "lineno": error.lineno,
            "colno": error.colno,
        },
    }
    _error_log.append(entry)
    return {"status": "logged"}


@app.get("/health")
async def health():
    return {"status": "ok"}


# Static files + root MUST be mounted AFTER API routes
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
async def root():
    return FileResponse("static/index.html")


@app.get("/bets")
async def bets_page():
    return FileResponse("static/bets.html")
