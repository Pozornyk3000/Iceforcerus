"""ICE FORCE: same-origin intake, durable local storage and email notifications."""
import json
import os
import re
import smtplib
import sqlite3
import ssl
import sys
from contextlib import contextmanager
from email.message import EmailMessage
from uuid import UUID

CATEGORIES = {"salt", "sand", "fertilizer", "feed", "reagent"}
ORIGINS = {"https://iceforcerus.com", "https://www.iceforcerus.com"}
DB = os.environ.get("ICEF_LEADS_DB", "/var/lib/iceforce/leads.sqlite3")
MAX_BODY = 4096
SUBJECT = "Заявка с сайта ICE FORCE"


@contextmanager
def database():
    # Start the dedicated service with UMask=0077 and a 0700 state directory.
    conn = sqlite3.connect(DB, timeout=5)
    try:
        with conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS lead
                         (id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                          received TEXT DEFAULT CURRENT_TIMESTAMP, sent TEXT)""")
            yield conn
    finally:
        conn.close()


def parse(raw):
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("consent") is not True:
        raise ValueError("missing consent")
    uid = data.get("request_id")
    if not isinstance(uid, str) or str(UUID(uid, version=4)) != uid:
        raise ValueError("bad id")
    values = {key: data.get(key) for key in ("phone", "name", "volume", "category")}
    for key, limit in {"phone": 32, "name": 100, "volume": 20, "category": 20}.items():
        value = values[key]
        if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
            raise ValueError("bad field")
        values[key] = value.strip()
    if not re.fullmatch(r"[0-9+(). -]+", values["phone"]) or not (
        10 <= len(re.sub(r"[^0-9]", "", values["phone"])) <= 15
    ):
        raise ValueError("bad phone")
    if values["category"] not in CATEGORIES:
        raise ValueError("bad category")
    values["consent"] = True
    return uid, json.dumps(values, ensure_ascii=False, sort_keys=True)


def application(environ, start_response):
    def reply(status, **data):
        start_response(status, [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ])
        return [json.dumps(data).encode()]

    if environ.get("PATH_INFO") != "/api/leads":
        return reply("404 Not Found", accepted=False)
    if environ.get("REQUEST_METHOD") != "POST":
        return reply("405 Method Not Allowed", accepted=False)
    if environ.get("HTTP_ORIGIN") not in ORIGINS:
        return reply("403 Forbidden", accepted=False)
    if environ.get("CONTENT_TYPE", "").split(";", 1)[0].strip().lower() != "application/json":
        return reply("415 Unsupported Media Type", accepted=False)
    try:
        size = int(environ.get("CONTENT_LENGTH") or "0")
    except ValueError:
        return reply("400 Bad Request", accepted=False)
    if not 0 < size <= MAX_BODY:
        return reply("413 Content Too Large", accepted=False)
    try:
        uid, payload = parse(environ["wsgi.input"].read(size))
    except (ValueError, TypeError, RecursionError):
        return reply("400 Bad Request", accepted=False)
    try:
        with database() as conn:
            cursor = conn.execute(
                "INSERT INTO lead(id, payload) VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
                (uid, payload),
            )
            if not cursor.rowcount:
                stored, = conn.execute("SELECT payload FROM lead WHERE id=?", (uid,)).fetchone()
                if stored != payload:
                    return reply("409 Conflict", accepted=False)
    except sqlite3.Error:
        print("ICE FORCE lead database unavailable", file=sys.stderr)
        return reply("503 Service Unavailable", accepted=False)
    return reply("202 Accepted", accepted=True)


def notification(uid):
    msg = EmailMessage()
    msg["From"] = os.environ["ICEF_SMTP_FROM"]
    msg["To"] = os.environ["ICEF_NOTIFY_TO"]
    msg["Subject"] = SUBJECT
    msg.set_content("Получена новая заявка на сайте ICE FORCE.\n"
                    f"Номер заявки: {uid}\n"
                    "Контактные данные доступны только в защищённом хранилище заявок.\n")
    return msg


def send_notification(uid):
    host = os.environ["ICEF_SMTP_HOST"]
    port = int(os.environ.get("ICEF_SMTP_PORT", "465"))
    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(host, port, timeout=10, context=ctx) as smtp:
        smtp.login(os.environ["ICEF_SMTP_USER"], os.environ["ICEF_SMTP_PASSWORD"])
        refused = smtp.send_message(notification(uid))
        if refused:
            raise RuntimeError("notification refused")


def notify_pending(send=send_notification):
    with database() as conn:
        pending = conn.execute("SELECT id FROM lead WHERE sent IS NULL ORDER BY received LIMIT 20").fetchall()
    for (uid,) in pending:
        send(uid)
        with database() as conn:
            conn.execute("UPDATE lead SET sent=CURRENT_TIMESTAMP WHERE id=?", (uid,))


if __name__ == "__main__":
    if sys.argv[1:] == ["notify"]:
        try:
            notify_pending()
        except Exception:
            sys.exit("ICE FORCE: notification failed; pending leads retained")
    elif len(sys.argv) == 3 and sys.argv[1] == "read":
        with database() as conn:
            row = conn.execute("SELECT received, payload FROM lead WHERE id=?", (sys.argv[2],)).fetchone()
        if row is None:
            sys.exit("Заявка не найдена")
        print(json.dumps({"received_utc": row[0], **json.loads(row[1])}, ensure_ascii=False))
    else:
        sys.exit("usage: leads.py notify | read REQUEST_ID")
