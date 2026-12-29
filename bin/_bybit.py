"""
Bybit checks and secret files for bin/bybit. Not for direct use. Runs on the server with plain python3.

    check <demo|real> <bot> [uid]   key and secret on stdin; prints "<uid> <USDT balance>" when the key is fine.
                                    With uid: a new key for the account that already trades, so trades may be open.
    save  <demo|real> <bot> <uid>   key and secret on stdin; writes the bot's secrets.json
    forget <bot>                    empties the key in it
    uid | balance | left <bot>      with the saved key: account id, USDT balance, open positions and orders
    env <NAME> <value>              sets a line in .env, or removes it when the value is empty

The key comes in on stdin and is never printed: arguments would show it in the process list and the shell history.
Every call to Bybit only reads.
"""
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BOTS = Path("freqtrade/user_data/bots")
HOSTS = {"demo": "https://api-demo.bybit.com", "real": "https://api.bybit.com"}
MADE_IN = {"demo": "Bybit's Demo Trading, not in the normal account", "real": "the normal account, not in Demo Trading"}
ERRORS = {
    10002: "this server's clock is wrong",
    10003: "it doesn't know this key",
    10004: "the secret doesn't belong to this key",
    10005: "the key may not read the account",
    10010: "the key is bound to another IP address than this server's",
    33004: "the key has expired",
}


def fail(text: str) -> None:
    sys.exit(text)


class Account:
    def __init__(self, mode: str, key: str, secret: str):
        self.mode, self.key, self.secret, self.host = mode, key, secret, HOSTS[mode]
        fake = os.environ.get("BYBIT_FAKE_URL")  # tests only: bin/bybit passes it on, never from .env
        if fake:
            if not re.fullmatch(r"http://127\.0\.0\.1:\d+", fake):
                fail("BYBIT_FAKE_URL is for tests and must be http://127.0.0.1:<port>.")
            self.host = f"{fake}/{mode}"

    def get(self, path: str, **params) -> dict:
        query, now, window = urlencode(params), str(int(time.time() * 1000)), "10000"
        sign = hmac.new(self.secret.encode(), (now + self.key + window + query).encode(), "sha256").hexdigest()
        request = Request(f"{self.host}{path}?{query}", headers={
            "X-BAPI-API-KEY": self.key, "X-BAPI-TIMESTAMP": now, "X-BAPI-RECV-WINDOW": window, "X-BAPI-SIGN": sign})
        try:
            with urlopen(request, timeout=15) as reply:
                body = json.load(reply)
        except HTTPError as err:
            fail(f"Bybit refused the request (HTTP {err.code}). Is this a {self.mode} key? It must be made in "
                 f"{MADE_IN[self.mode]}.")
        except (URLError, OSError, ValueError) as err:
            fail(f"Bybit didn't answer: {err}")
        code = body.get("retCode")
        if code != 0:
            # Bybit repeats the key in some messages
            text = ERRORS.get(code) or str(body.get("retMsg")).replace(self.key, "***")
            hint = f" It must be made in {MADE_IN[self.mode]}." if code == 10003 else ""
            fail(f"Bybit says: {text} (code {code}).{hint}")
        return body["result"]

    def balance(self) -> float:
        accounts = self.get("/v5/account/wallet-balance", accountType="UNIFIED", coin="USDT")["list"]
        coins = [c for a in accounts for c in a["coin"] if c["coin"] == "USDT"]
        return float(coins[0]["walletBalance"] or 0) if coins else 0.0

    def left(self) -> list[str]:
        """What is open in the account: positions and orders in USDT contracts."""
        both = {"category": "linear", "settleCoin": "USDT"}
        positions = self.get("/v5/position/list", limit=200, **both)["list"]
        orders = self.get("/v5/order/realtime", limit=50, **both)["list"]
        return ([f"position {p['symbol']} {p['side']}" for p in positions if float(p["size"] or 0)]
                + [f"order {o['symbol']} {o['side']} {o['orderStatus']}" for o in orders])


def file_of(bot: str) -> Path:
    return BOTS / bot / "secrets.json"


def load(bot: str) -> dict:
    try:
        return json.loads(file_of(bot).read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        fail(f"{file_of(bot)} is not valid JSON. Correct or delete it first.")


def saved(bot: str) -> Account:
    exchange = load(bot).get("exchange", {})
    if not exchange.get("key"):
        fail(f"No key is saved for {bot}.")
    return Account("demo" if exchange.get("demo_trading") else "real", exchange["key"], exchange["secret"])


def write(path: Path, text: str) -> None:
    """Whole or not at all, and readable only by you."""
    path = path.resolve()
    fd, tmp = tempfile.mkstemp(dir=path.parent)  # mode 600
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def key_from_stdin() -> tuple[str, str]:
    key, secret = (sys.stdin.readline().strip() for _ in range(2))
    if not all(re.fullmatch(r"[A-Za-z0-9]{10,100}", part) for part in (key, secret)):
        fail("That is not a Bybit key and secret: both are only letters and digits.")
    return key, secret


def refuse_shared(bot: str, name: str, value: str, what: str) -> None:
    for path in BOTS.glob("*-bybit/secrets.json"):
        other = path.parent.name
        if other != bot and value and load(other).get("exchange", {}).get(name) == value:
            fail(f"{other.removesuffix('-bybit')} already uses this {what}. Every strategy needs its own Bybit "
                 "sub-account and key: two strategies in one account would close each other's trades.")


def check(mode: str, bot: str, trading_uid: str = "") -> None:
    key, secret = key_from_stdin()
    refuse_shared(bot, "key", key, "key")
    account = Account(mode, key, secret)
    info = account.get("/v5/user/query-api")
    may = info.get("permissions") or {}
    if info.get("readOnly") or not {"Order", "Position"} <= set(may.get("ContractTrade") or []):
        fail("This key may not trade derivatives. Make one with Read-Write and, under Contract, Orders and Positions.")
    if "Withdraw" in (may.get("Wallet") or []):
        fail("This key may withdraw money, and a trading key must never be able to. Make one without the Withdrawal "
             "permission, and delete this one.")
    uid = str(info["userID"])
    refuse_shared(bot, "uid", uid, "Bybit account")
    if trading_uid and uid != trading_uid:
        fail("This key belongs to another Bybit account than the one that is trading. Switch it off first.")
    balance = account.balance()
    if round(balance, 2) <= 0:
        fail("The account has no USDT in its Unified Trading account. Transfer some first.")
    if not trading_uid and (left := account.left()):
        fail(f"The account isn't empty: {', '.join(left)}. Close that, or use a sub-account where nothing else trades.")
    print(uid, f"{balance:.2f}")


def save(mode: str, bot: str, uid: str) -> None:
    key, secret = key_from_stdin()
    d = load(bot)  # keeps the Telegram settings and passwords of the last time
    d["dry_run"] = False
    d["exchange"] = {"key": key, "secret": secret, "uid": uid, "demo_trading": mode == "demo"}
    d.setdefault("telegram", {"enabled": False, "token": "", "chat_id": "", "authorized_users": []})
    d.setdefault("api_server", {"username": "dejan", "password": secrets.token_hex(16),
                                "jwt_secret_key": secrets.token_hex(32), "ws_token": secrets.token_hex(16)})
    write(file_of(bot), json.dumps(d, indent=2) + "\n")


def forget(bot: str) -> None:
    d = load(bot)
    if d:
        d["exchange"] = {**d.get("exchange", {}), "key": "", "secret": "", "uid": ""}
        write(file_of(bot), json.dumps(d, indent=2) + "\n")


def env(name: str, value: str) -> None:
    lines = [line for line in Path(".env").read_text().splitlines() if not line.startswith(f"{name}=")]
    write(Path(".env"), "\n".join(lines + ([f"{name}={value}"] if value else [])) + "\n")


COMMANDS = {
    "check": check, "save": save, "forget": forget, "env": env,
    "uid": lambda bot: print(load(bot).get("exchange", {}).get("uid", "")),
    "balance": lambda bot: print(f"{saved(bot).balance():.2f}"),
    "left": lambda bot: print("\n".join(saved(bot).left())),
}

if __name__ == "__main__":
    COMMANDS[sys.argv[1]](*sys.argv[2:])
