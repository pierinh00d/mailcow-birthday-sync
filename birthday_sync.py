#!/usr/bin/env python3
"""
Sincronizza i compleanni dalle rubriche (CardDAV) di tutti i mailbox Mailcow
in un calendario "Compleanni" (CalDAV) dentro SOGo, per ogni utente.

Flusso per ogni mailbox attiva:
  1. API Mailcow: elenco mailbox + app-password dedicata "birthday-sync"
     (protocollo dav_access soltanto, password derivata da SYNC_SECRET)
  2. CardDAV: legge i BDAY da tutte le rubriche dell'utente
  3. CalDAV: crea il calendario se manca, poi crea/aggiorna/elimina
     gli eventi annuali "tutto il giorno" (idempotente, nessuno stato locale)
"""
import argparse
import hashlib
import hmac
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, urljoin
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

import requests

log = logging.getLogger("birthday-sync")

# --------------------------------------------------------------------------
# Configurazione (variabili d'ambiente)
# --------------------------------------------------------------------------
HOST = os.environ.get("MAILCOW_HOSTNAME", "")
API_KEY = os.environ.get("MAILCOW_API_KEY", "")
SECRET = os.environ.get("SYNC_SECRET", "")
CAL_NAME = os.environ.get("CALENDAR_NAME", "Compleanni")
CAL_ID = os.environ.get("CALENDAR_ID", "compleanni")
CAL_COLOR = os.environ.get("CALENDAR_COLOR", "#E91E63")
SUMMARY_TPL = os.environ.get("SUMMARY_TEMPLATE", "Compleanno di {name}")
ALARM_HOUR = os.environ.get("ALARM_HOUR", "").strip()  # es. "9" -> promemoria alle 09:00
VERIFY_TLS = os.environ.get("VERIFY_TLS", "true").lower() not in ("0", "false", "no")
INTERVAL = int(os.environ.get("INTERVAL_SECONDS", "900"))
ONLY_USERS = {u.strip().lower() for u in os.environ.get("ONLY_USERS", "").split(",") if u.strip()}
HEALTH_FILE = "/tmp/birthday-sync.last"

APP_NAME = "birthday-sync"
UID_SUFFIX = "@mailcow-birthdays"
NS_DAV = "{DAV:}"
NS_CARD = "{urn:ietf:params:xml:ns:carddav}"
NS_CAL = "{urn:ietf:params:xml:ns:caldav}"
XML_HDR = {"Content-Type": "application/xml; charset=utf-8"}


class DavError(RuntimeError):
    def __init__(self, status, method, url, text):
        super().__init__(f"{method} {url} -> HTTP {status}: {text}")
        self.status = status


# --------------------------------------------------------------------------
# API Mailcow
# --------------------------------------------------------------------------
def mc(method, path, **kw):
    r = requests.request(
        method,
        f"https://{HOST}/api/v1/{path}",
        headers={"X-API-Key": API_KEY},
        verify=VERIFY_TLS,
        timeout=30,
        **kw,
    )
    r.raise_for_status()
    data = r.json()
    # Le scritture Mailcow rispondono 200 anche in caso di errore applicativo
    items = data if isinstance(data, list) else [data]
    if method != "GET":
        for it in items:
            if isinstance(it, dict) and it.get("type") in ("danger", "error"):
                raise RuntimeError(f"Mailcow API {path}: {it.get('msg')}")
    return data


def list_mailboxes():
    users = []

    for mb in mc("GET", "get/mailbox/all"):
        # mailbox attiva
        if str(mb.get("active")) not in ("1", "True", "true"):
            continue

        # esclude alias e oggetti non mailbox
        if mb.get("kind"):
            continue

        attrs = mb.get("attributes") or {}

        # verifica accesso DAV invece di sogo_access
        if str(attrs.get("dav_access", "1")) != "1":
            continue

        user = mb["username"]

        if ONLY_USERS and user.lower() not in ONLY_USERS:
            continue

        users.append(user)

    log.info("Trovate %d mailbox abilitate DAV", len(users))
    return users

def derive_password(user):
    digest = hmac.new(SECRET.encode(), user.lower().encode(), hashlib.sha256).hexdigest()
    # suffisso fisso per soddisfare eventuali policy di complessità
    return digest[:32] + "-Aa1"


def app_passwords(user):
    data = mc("GET", f"get/app-passwd/all/{quote(user, safe='@')}")
    if not isinstance(data, list):
        return []
    return [x for x in data if (x.get("name") or x.get("app_name")) == APP_NAME]


def ensure_app_password(user, recreate=False):
    """Ritorna (password, creata_ora)."""
    existing = app_passwords(user)
    if existing and recreate:
        mc("POST", "delete/app-passwd", json=[x["id"] for x in existing])
        existing = []
    if existing:
        return derive_password(user), False
    pw = derive_password(user)
    mc(
        "POST",
        "add/app-passwd",
        json={
            "username": user,
            "app_name": APP_NAME,
            "app_passwd": pw,
            "app_passwd2": pw,
            "protocols": ["dav_access"],
            "active": "1",
        },
    )
    return pw, True


# --------------------------------------------------------------------------
# Client DAV minimale
# --------------------------------------------------------------------------
class Dav:
    def __init__(self, user, password):
        self.s = requests.Session()
        self.s.auth = (user, password)
        self.s.verify = VERIFY_TLS

    def req(self, method, url, body=None, headers=None, ok=(200, 201, 204, 207)):
        if isinstance(body, str):
            body = body.encode("utf-8")
        r = self.s.request(method, url, data=body, headers=headers or {}, timeout=60)
        if r.status_code not in ok:
            raise DavError(r.status_code, method, url, r.text[:300])
        return r


def connect(user):
    """Autentica via DAV con l'app-password; la (ri)crea se necessario."""
    base = f"https://{HOST}/SOGo/dav/{quote(user, safe='@')}"
    pw, created = ensure_app_password(user)
    recreated = False
    for attempt in range(3):
        dav = Dav(user, pw)
        try:
            dav.req("PROPFIND", base + "/", PROPFIND_NAME, {"Depth": "0", **XML_HDR})
            return dav, base
        except DavError as e:
            if e.status != 401 or attempt == 2:
                raise
            if created and attempt == 0:
                time.sleep(3)  # propagazione dell'app-password appena creata
            elif not recreated:
                pw, created = ensure_app_password(user, recreate=True)
                recreated = True
            else:
                time.sleep(3)
    raise RuntimeError("unreachable")


PROPFIND_NAME = (
    '<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
    "<d:displayname/><d:resourcetype/></d:prop></d:propfind>"
)
AB_QUERY = (
    '<?xml version="1.0"?>'
    '<c:addressbook-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
    "<d:prop><d:getetag/><c:address-data/></d:prop></c:addressbook-query>"
)
CAL_QUERY = (
    '<?xml version="1.0"?>'
    '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
    "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
    '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT"/>'
    "</c:comp-filter></c:filter></c:calendar-query>"
)


def list_collections(dav, home_url, kind):
    """Elenca le collezioni (url assoluto, displayname) di tipo addressbook/calendar."""
    r = dav.req("PROPFIND", home_url, PROPFIND_NAME, {"Depth": "1", **XML_HDR})
    wanted = NS_CARD + "addressbook" if kind == "addressbook" else NS_CAL + "calendar"
    out = []
    for resp in ET.fromstring(r.content).findall(NS_DAV + "response"):
        rt = resp.find(f".//{NS_DAV}resourcetype")
        if rt is None or wanted not in [c.tag for c in rt]:
            continue
        href = resp.findtext(NS_DAV + "href")
        name = resp.findtext(f".//{NS_DAV}displayname") or ""
        out.append((urljoin(home_url, href), name))
    return out


# --------------------------------------------------------------------------
# vCard
# --------------------------------------------------------------------------
def unescape_vcard(v):
    return (
        v.replace("\\n", " ").replace("\\N", " ").replace("\\,", ",")
        .replace("\\;", ";").replace("\\\\", "\\")
    )


def parse_vcard(text):
    text = re.sub(r"\r?\n[ \t]", "", text)  # unfold
    props = {}
    for line in re.split(r"\r?\n", text):
        if ":" not in line:
            continue
        left, value = line.split(":", 1)
        name = left.split(";", 1)[0].upper()
        if "." in name:  # gruppi tipo item1.BDAY
            name = name.split(".", 1)[1]
        if name == "BDAY" and "BDAY" not in props and "X-APPLE-OMIT-YEAR" in left.upper():
            props["_OMIT_YEAR"] = "1"
        props.setdefault(name, value.strip())
    name = props.get("FN", "")
    if not name and props.get("N"):
        parts = [p for p in props["N"].split(";")]
        # N: cognome;nome;secondo;prefisso;suffisso
        name = " ".join(p for p in (parts[1:2] + parts[0:1]) if p)
    if not name:
        name = props.get("ORG", "").replace(";", " ").strip()
    return {
        "uid": props.get("UID", ""),
        "name": unescape_vcard(name).strip(),
        "bday": props.get("BDAY", ""),
        "omit_year": "_OMIT_YEAR" in props,
    }


def parse_bday(value, ignore_year=False):
    """Ritorna (anno|None, mese, giorno) oppure None se non valida."""
    v = value.strip().split("T")[0]
    year = None
    m = re.fullmatch(r"(\d{4})-?(\d{2})-?(\d{2})", v)
    if m:
        year, month, day = int(m[1]), int(m[2]), int(m[3])
    else:
        # senza anno: --MMDD, --MM-DD, ----MMDD, XXXX-MM-DD
        m = re.fullmatch(r"(?:--|----|XXXX-?)(\d{2})-?(\d{2})", v, re.I)
        if not m:
            return None
        month, day = int(m[1]), int(m[2])
    # anno sconosciuto: 0000, 1604 (Apple) o parametro X-APPLE-OMIT-YEAR sul BDAY
    if ignore_year or year in (0, 1604):
        year = None
    try:
        date(year or 2000, month, day)  # 2000 è bisestile: ammette il 29/02
    except ValueError:
        return None
    return year, month, day


def collect_birthdays(dav, base):
    out = {}

    for url, name in list_collections(
        dav,
        f"{base}/Contacts/",
        "addressbook"
    ):

        # ignora GAL e rubriche condivise
        if "/Contacts/personal/" not in url:
            continue

        r = dav.req(
            "REPORT",
            url,
            AB_QUERY,
            {"Depth": "1", **XML_HDR}
        )

        for resp in ET.fromstring(r.content).findall(NS_DAV + "response"):
            data = resp.findtext(f".//{NS_CARD}address-data")

            if not data or "BDAY" not in data.upper():
                continue

            card = parse_vcard(data)

            bd = parse_bday(card["bday"], card["omit_year"]) if card["bday"] else None

            if not bd or not card["name"]:
                continue

            ident = (
                card["uid"]
                or resp.findtext(NS_DAV + "href")
                or card["name"]
            )

            out[
                hashlib.sha1(
                    ident.encode()
                ).hexdigest()[:24]
            ] = (
                card["name"],
                *bd
            )

    return out

# --------------------------------------------------------------------------
# iCalendar
# --------------------------------------------------------------------------
def ics_escape(t):
    return t.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def fold(line):
    b = line.encode("utf-8")
    parts = []
    while len(b) > 75:
        cut = 75
        while (b[cut] & 0xC0) == 0x80:  # non spezzare un carattere UTF-8
            cut -= 1
        parts.append(b[:cut].decode("utf-8"))
        b = b" " + b[cut:]
    parts.append(b.decode("utf-8"))
    return "\r\n".join(parts)


def build_event(key, name, year, month, day):
    """Ritorna (uid, nome_file, ics, hash_contenuto)."""
    uid = f"bday-{key}{UID_SUFFIX}"
    start = date(year or 2000, month, day)
    end = start + timedelta(days=1)
    rrule = "FREQ=YEARLY"
    if (month, day) == (2, 29):
        rrule += ";BYMONTH=2;BYMONTHDAY=-1"  # negli anni non bisestili: 28/02
    summary = SUMMARY_TPL.format(name=name)

    body = [
        f"UID:{uid}",
        f"DTSTART;VALUE=DATE:{start:%Y%m%d}",
        f"DTEND;VALUE=DATE:{end:%Y%m%d}",
        f"RRULE:{rrule}",
        f"SUMMARY:{ics_escape(summary)}",
        "TRANSP:TRANSPARENT",
        "CLASS:PRIVATE",
    ]
    if year:
        body.append(f"DESCRIPTION:{ics_escape(f'Data di nascita: {day:02d}/{month:02d}/{year:04d}')}")
    if ALARM_HOUR.isdigit():
        body += [
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{ics_escape(summary)}",
            f"TRIGGER;RELATED=START:PT{int(ALARM_HOUR)}H",
            "END:VALARM",
        ]
    content_hash = hashlib.sha256("\n".join(["v1", *body]).encode()).hexdigest()[:16]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = (
        ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//mailcow-birthday-sync//IT",
         "CALSCALE:GREGORIAN", "BEGIN:VEVENT", f"DTSTAMP:{stamp}"]
        + body
        + [f"X-BDAYSYNC-HASH:{content_hash}", "END:VEVENT", "END:VCALENDAR"]
    )
    ics = "\r\n".join(fold(l) for l in lines) + "\r\n"
    return uid, f"bday-{key}.ics", ics, content_hash


# --------------------------------------------------------------------------
# Calendario
# --------------------------------------------------------------------------
def find_calendar(dav, home):
    for url, name in list_collections(dav, home, "calendar"):
        if name == CAL_NAME or url.rstrip("/").rsplit("/", 1)[-1] == CAL_ID:
            return url
    return None


def ensure_calendar(dav, base):
    home = f"{base}/Calendar/"
    url = find_calendar(dav, home)
    if url:
        return url
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<c:mkcalendar xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" '
        'xmlns:a="http://apple.com/ns/ical/"><d:set><d:prop>'
        f"<d:displayname>{xml_escape(CAL_NAME)}</d:displayname>"
        f"<a:calendar-color>{xml_escape(CAL_COLOR)}</a:calendar-color>"
        '<c:supported-calendar-component-set><c:comp name="VEVENT"/>'
        "</c:supported-calendar-component-set></d:prop></d:set></c:mkcalendar>"
    )
    dav.req("MKCALENDAR", f"{home}{CAL_ID}/", body, XML_HDR, ok=(201,))
    log.info("calendario '%s' creato", CAL_NAME)
    return find_calendar(dav, home) or f"{home}{CAL_ID}/"


def existing_events(dav, cal_url):
    r = dav.req("REPORT", cal_url, CAL_QUERY, {"Depth": "1", **XML_HDR})
    out = {}
    for resp in ET.fromstring(r.content).findall(NS_DAV + "response"):
        data = resp.findtext(f".//{NS_CAL}calendar-data") or ""
        data = re.sub(r"\r?\n[ \t]", "", data)
        uid = re.search(r"^UID:(.+?)\r?$", data, re.M)
        if not uid:
            continue
        h = re.search(r"^X-BDAYSYNC-HASH:(\S+)", data, re.M)
        href = urljoin(cal_url, resp.findtext(NS_DAV + "href"))
        out[uid.group(1).strip()] = (href, h.group(1) if h else None)
    return out


def sync_user(user):
    dav, base = connect(user)
    birthdays = collect_birthdays(dav, base)
    cal = ensure_calendar(dav, base)
    existing = existing_events(dav, cal)

    created = updated = deleted = same = 0
    desired = set()
    for key, (name, year, month, day) in birthdays.items():
        uid, fname, ics, h = build_event(key, name, year, month, day)
        desired.add(uid)
        ex = existing.get(uid)
        if ex and ex[1] == h:
            same += 1
            continue
        dav.req(
            "PUT", ex[0] if ex else urljoin(cal, fname), ics,
            {"Content-Type": "text/calendar; charset=utf-8"}, ok=(200, 201, 204),
        )
        updated, created = (updated + 1, created) if ex else (updated, created + 1)

    for uid, (href, _) in existing.items():
        if uid.startswith("bday-") and uid.endswith(UID_SUFFIX) and uid not in desired:
            dav.req("DELETE", href, ok=(200, 204, 404))
            deleted += 1

    log.info(
        "%s: %d compleanni | nuovi %d, aggiornati %d, rimossi %d, invariati %d",
        user, len(birthdays), created, updated, deleted, same,
    )


def run_once():
    errors = 0
    try:
        users = list_mailboxes()
    except Exception:
        log.exception("impossibile ottenere l'elenco mailbox da Mailcow")
        return 1
    for user in users:
        try:
            sync_user(user)
        except Exception:
            errors += 1
            log.exception("%s: sincronizzazione fallita", user)
    with open(HEALTH_FILE, "w") as f:
        f.write(str(int(time.time())))
    return 1 if errors else 0


def healthcheck():
    try:
        age = time.time() - os.path.getmtime(HEALTH_FILE)
    except OSError:
        return 1
    return 0 if age < INTERVAL * 2 + 120 else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="esegue una volta ed esce")
    ap.add_argument("--healthcheck", action="store_true")
    args = ap.parse_args()

    if args.healthcheck:
        sys.exit(healthcheck())

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    missing = [n for n, v in (("MAILCOW_HOSTNAME", HOST), ("MAILCOW_API_KEY", API_KEY),
                              ("SYNC_SECRET", SECRET)) if not v]
    if missing:
        log.error("variabili d'ambiente mancanti: %s", ", ".join(missing))
        sys.exit(2)

    if args.once:
        sys.exit(run_once())
    while True:
        started = time.time()
        run_once()
        time.sleep(max(5, INTERVAL - (time.time() - started)))


if __name__ == "__main__":
    main()
