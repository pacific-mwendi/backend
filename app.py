import os
import time
from functools import wraps

import requests
from flask import Flask, g, jsonify, request
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from itsdangerous import BadData, URLSafeTimedSerializer
from psycopg.errors import UniqueViolation
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from database import connect, init_db

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)  # real visitor address behind Tailscale
CORS(app, origins=os.getenv("FRONTEND_URL", "https://hswd2.netlify.app").rstrip("/"))
limiter = Limiter(get_remote_address, app=app, storage_uri="memory://")
tokens = URLSafeTimedSerializer(os.environ["SECRET_KEY"], salt="login")
init_db()

BINANCE = "https://data-api.binance.vision/api/v3"
cache = {"at": 0, "data": None}


def body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def error(message, code):
    return jsonify(error=message), code


def signed_in(user):
    return {"token": tokens.dumps(user["id"]),
            "user": {"name": user["name"], "email": user["email"]}}


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        try:
            user_id = tokens.loads(token, max_age=86400)
        except BadData:
            return error("Please log in again.", 401)
        with connect() as db:
            g.user = db.execute("SELECT name, email FROM users WHERE id = %s", (user_id,)).fetchone()
        if not g.user:
            return error("Account not found.", 401)
        return view(*args, **kwargs)
    return wrapper


@app.get("/api/health")
def health():
    with connect() as db:
        db.execute("SELECT 1")
    return jsonify(status="ok", database="connected")


@app.get("/api/site")
def site():
    """The page text, so the frontend holds no content of its own."""
    return jsonify(
        title="Bitcoin Watch",
        tagline="Create a free account and follow the price of Bitcoin.",
        register_button="Create account",
        login_button="Log in",
        logout_button="Log out",
    )


@app.post("/api/register")
@limiter.limit("5 per minute")
def register():
    data = body()
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    if not name or "@" not in email or len(password) < 8:
        return error("Enter a name, a valid email and a password of 8+ characters.", 400)
    try:
        with connect() as db:
            user = db.execute(
                "INSERT INTO users (name, email, password_hash) VALUES (%s, %s, %s) "
                "RETURNING id, name, email",
                (name, email, generate_password_hash(password)),
            ).fetchone()
    except UniqueViolation:
        return error("That email already has an account.", 409)
    return jsonify(signed_in(user)), 201


@app.post("/api/login")
@limiter.limit("10 per minute")
def login():
    data = body()
    email = str(data.get("email", "")).strip().lower()
    with connect() as db:
        user = db.execute("SELECT * FROM users WHERE email = %s", (email,)).fetchone()
    if not user or not check_password_hash(user["password_hash"], str(data.get("password", ""))):
        return error("Wrong email or password.", 401)
    return jsonify(signed_in(user))


@app.get("/api/me")
@login_required
def me():
    return jsonify(g.user)


@app.get("/api/bitcoin")
@login_required
def bitcoin():
    if time.time() - cache["at"] > 10:  # ask Binance at most every 10 seconds
        try:
            ticker = requests.get(f"{BINANCE}/ticker/24hr", params={"symbol": "BTCUSDT"}, timeout=10)
            ticker.raise_for_status()
            candles = requests.get(f"{BINANCE}/klines", timeout=10,
                                   params={"symbol": "BTCUSDT", "interval": "1h", "limit": 24})
            candles.raise_for_status()
        except requests.RequestException:
            return error("Price is unavailable. Try again shortly.", 502)
        t = ticker.json()
        cache["data"] = {
            "symbol": "BTC/USDT",
            "price": float(t["lastPrice"]),
            "change_percent": float(t["priceChangePercent"]),
            "high": float(t["highPrice"]),
            "low": float(t["lowPrice"]),
            "history": [{"time": c[0], "price": float(c[4])} for c in candles.json()],
        }
        cache["at"] = time.time()
    return jsonify(cache["data"])
