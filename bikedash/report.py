"""Morgen-Report: heutige Empfehlung aufs Handy, sobald die Whoop-Recovery da ist.

Push läuft über ntfy.sh (kostenlos, ohne Konto): in der ntfy-App auf dem Handy
ein selbst gewähltes Thema abonnieren und dasselbe Thema in der Einrichtung
unter [report] ntfy_topic eintragen.

**Zeitpunkt — ereignisgesteuert statt Uhrzeit.** Eine feste Uhrzeit (früher
06:30) war zu früh: Whoop rechnet die Recovery erst nach dem Aufwachen, und bis
der Sync sie geholt hat, stünde im Report die von gestern — ohne es zu sagen.
Deshalb entscheidet ``due()`` bei jedem Sync-Lauf im Morgenfenster:

- heute schon gesendet → nichts
- heutige Recovery in der Datenbank → jetzt senden
- Frist (``DEADLINE``, 10:00 deutscher Zeit) erreicht → senden, mit Hinweis,
  dass die Recovery fehlt und die Empfehlung den Stand von gestern hat
- sonst → warten

Der Sync-Workflow läuft dafür morgens alle 15 Minuten (``sync.yml``). Der
Marker ``report_sent_date`` liegt in ``app_kv``, damit auch bei überlappenden
Läufen nur ein Push pro Tag rausgeht.

**Inhalt — die erste Zeile trägt die Entscheidung.** Am Sperrbildschirm sind
drei, vier Zeilen sichtbar; alles Wichtige steht deshalb vorn: Einheit, Dauer,
Watt, und ob das Workout in Zwift liegt. Wetter nur, wenn Draußenfahren
überhaupt in Frage kommt (kein Ruhetag) — in der Indoor-Saison ist es Rauschen.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from . import config, dataprep, fitness, form, fuel, recommend, store, weather, zwift

TZ = ZoneInfo("Europe/Berlin")
EARLIEST = dt.time(6, 0)    # vorher nie – auch wenn Whoop nachts etwas liefert
DEADLINE = dt.time(10, 0)   # spätestens dann, notfalls ohne heutige Recovery
KV_SENT = "report_sent_date"

SHORT = {"RECOVERY": "Erholung Z1", "ENDURANCE": "Grundlage Z2",
         "TEMPO": "Tempo Z3", "THRESHOLD": "Schwelle Z4", "VO2MAX": "4×4 Z5", "REST": "Ruhetag"}


# ---------------------------------------------------------------------------
# Wann senden?
# ---------------------------------------------------------------------------

def _wake_date(row: Any) -> dt.date | None:
    """Tag, an dem die Recovery entstanden ist (deutsche Zeit).

    Die Spalte ``date`` ist der Beginn des Whoop-Zyklus — und der beginnt beim
    Einschlafen. Wer vor 02:00 deutscher Zeit schläft, bekommt die Recovery von
    heute Morgen unter dem *gestrigen* Datum. Deshalb zählt Whoops
    ``created_at`` (Zeitpunkt der Berechnung = Aufwachen); nur wenn das fehlt,
    das Zyklusdatum.
    """
    try:
        created = json.loads(row.get("raw_json") or "{}").get("created_at")
    except (TypeError, ValueError):
        created = None
    if created:
        try:
            ts = dt.datetime.fromisoformat(str(created).replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=dt.timezone.utc)
            return ts.astimezone(TZ).date()
        except ValueError:
            pass
    d = row.get("date")
    return d.date() if pd.notna(d) else None


def recovery_present(today: dt.date) -> bool:
    """Liegt die Whoop-Recovery von heute Morgen schon in der Datenbank?"""
    try:
        rec = dataprep.prep_recovery()
    except Exception:  # noqa: BLE001
        return False
    if rec.empty:
        return False
    scored = rec[rec["recovery_score"].notna()]
    return any(_wake_date(r) == today for _, r in scored.iterrows())


def last_sent() -> dt.date | None:
    raw = store.get_kv(KV_SENT)
    if not raw:
        return None
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        return None


def mark_sent(today: dt.date) -> None:
    store.set_kv(KV_SENT, today.isoformat())


def due(now_local: dt.datetime, has_recovery: bool,
        sent: dt.date | None) -> tuple[bool, str]:
    """(senden?, Begründung) – rein, ohne Datenbank, damit testbar."""
    today = now_local.date()
    if sent == today:
        return False, "heute schon gesendet"
    if now_local.time() < EARLIEST:
        return False, f"vor {EARLIEST:%H:%M} Uhr wird nicht gesendet"
    if has_recovery:
        return True, "heutige Whoop-Recovery ist da"
    if now_local.time() >= DEADLINE:
        return True, f"Frist {DEADLINE:%H:%M} Uhr erreicht, Recovery fehlt noch"
    return False, "wartet auf die heutige Whoop-Recovery"


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def _watts(rc: Any) -> str:
    if not rc.power_plan:
        return ""
    main = [b for b in rc.power_plan if b["label"] not in ("Einfahren", "Ausfahren")]
    if not main:
        return ""
    b = main[0]
    return f"{int(round((b['low_w'] + b['high_w']) / 2))} W"


def build_text(cfg: dict[str, Any], today: dt.date | None = None,
               stale_recovery: bool = False) -> tuple[str, str]:
    """Gibt (Titel, Nachricht) für den heutigen Report zurück.

    Der Titel bleibt Latin-1-tauglich (HTTP-Header); der Text darf alles.
    """
    today = today or dt.date.today()
    rc = recommend.build(today)
    short = SHORT.get(rc.kind, rc.title)

    if rc.kind == "REST":
        title = "Heute: Ruhetag"
    else:
        mid = int(sum(rc.duration_min) / 2)
        w = _watts(rc)
        title = f"Heute: {short} · {mid} min" + (f" · {w}" if w else "")

    parts: list[str] = []
    if stale_recovery:
        parts.append("Whoop-Recovery von heute fehlt noch — Empfehlung mit dem Stand von gestern.")

    if rc.kind == "REST":
        parts.append("Erhol dich gut. 🌱")
    else:
        power = f", {rc.power_low}–{rc.power_high} W" if rc.power_low else ""
        hr = f" (HF {rc.hr_low}–{rc.hr_high})" if rc.hr_low else ""
        parts.append(f"{rc.title}: {rc.duration_min[0]}–{rc.duration_min[1]} min{power}{hr}, "
                     f"Trittfrequenz {rc.cadence}.")
        if rc.short_duration_min:
            sw = f" ({rc.short_summary})" if rc.short_summary else ""
            parts.append(f"Wenig Kraft? Kurz-Variante: {rc.short_duration_min} min{sw}.")
        last = zwift.last_result()
        if last is not None and last.ok and last.date == today.isoformat():
            both = " — voll und kurz" if last.short_status in ("sent", "updated", "unchanged") else ""
            parts.append(f"Zwift: Workout liegt bereit{both} (Workouts → Custom → Intervals.icu).")
    for w in rc.warnings:
        parts.append(f"⚠️ {w}")
    line = fuel_line(rc, today)
    if line:
        parts.append(line)

    why = rc.rationale[-1] if rc.rationale else ""
    rec = f"Recovery {rc.recovery_score:.0f} %" if rc.recovery_score is not None else "Keine Recovery"
    parts.append(f"{rec} · {why}" if why else f"{rec}.")

    if rc.target_load:
        pct = int(round(100 * rc.week_load / rc.target_load))
        parts.append(f"Woche: {rc.week_load:.0f}/{rc.target_load:.0f} Last ({pct} %), "
                     f"{rc.week_hours:.1f}/{rc.target_hours:.1f} h.")
    else:
        parts.append(f"Woche bisher {rc.week_hours:.1f}/{rc.target_hours:.1f} h.")

    if rc.kind != "REST":
        wx = weather.current(cfg)
        if wx is not None:
            parts.append(f"Draußen: {wx.icon} {wx.temp_c:.0f} °C, Wind {wx.wind_kmh:.0f} km/h "
                         f"aus {wx.wind_dir}, Regen {wx.precip_prob} %.")
            tips = weather.advice(wx)
            if tips and not tips[0].startswith("👍"):
                parts.append(tips[0])

    fdf = form.compute(dataprep.prep_rides())
    if len(fdf) >= 7:
        cur = fdf.iloc[-1]
        status, _ = form.interpret(cur["tsb"])
        parts.append(f"Form (TSB) {cur['tsb']:+.0f} — {status}.")

    line = fitness_line(today)
    if line:
        parts.append(line)

    return title, "\n".join(parts)


def fuel_line(rc: Any, today: dt.date | None = None) -> str:
    """Eine Zeile „so viel extra essen" — direkt unter der Einheit, weil man
    morgens noch einkaufen bzw. vorbereiten kann."""
    try:
        fp = fuel.for_recommendation(rc, today)
    except Exception:  # noqa: BLE001 – eine Hinweiszeile kippt keinen Report
        return ""
    if not fp.available:
        return "🍽 Ruhetag: kein Extra nötig — normale Mahlzeiten zählen trotzdem." \
            if rc.kind == "REST" else ""
    bits = [f"{p.title.lower()} {p.portions[0].label}" for p in fp.phases]
    line = f"🍽 Extra essen ≈ {fp.kcal_extra} kcal: " + " · ".join(bits) + "."
    if fp.fluid_text:
        line += f" {fp.fluid_text}."
    return line


def fitness_line(today: dt.date | None = None) -> str:
    """Eine Zeile Fortschritt für den Push — der tägliche „number go high"-Blick.

    Bewusst am Ende der Nachricht: die Trainingsentscheidung steht vorn, das
    hier ist Motivation. ``persist=False``, damit ein Cron-Lauf nie das
    Ausgangsniveau festschreibt (siehe `bikedash/fitness.py`).
    """
    try:
        fi = fitness.compute(today, persist=False)
    except Exception:  # noqa: BLE001 – eine Motivationszeile kippt keinen Report
        return ""
    if not fi.available:
        return ""
    txt = f"Fitness-Index {fi.score:.1f} ({fi.tier})"
    if fi.delta_30 is not None and abs(fi.delta_30) >= 0.1:
        txt += f", {fi.delta_30:+.1f} in 30 Tagen"
    if fi.best is not None and fi.score >= fi.best - 0.01:
        return txt + " — neuer Bestwert! 🏆"
    return txt + "."


# ---------------------------------------------------------------------------
# Senden
# ---------------------------------------------------------------------------

def topic(cfg: dict[str, Any]) -> str:
    t = str(cfg.get("report", {}).get("ntfy_topic", "")).strip()
    return "" if t.startswith("DEIN") else t


def send_push(cfg: dict[str, Any], title: str, message: str) -> bool:
    """Schickt den Report per ntfy ans Handy. True bei Erfolg."""
    t = topic(cfg)
    if not t:
        return False
    headers = {"Title": title.encode("latin-1", "replace").decode("latin-1"),
               "Tags": "bike", "Priority": "default"}
    # Tipp auf die Nachricht öffnet das Dashboard (optional).
    url = str(cfg.get("report", {}).get("dashboard_url", "")).strip()
    if url.startswith("http"):
        headers["Click"] = url
    try:
        resp = requests.post(f"https://ntfy.sh/{t}", data=message.encode("utf-8"),
                             headers=headers, timeout=20)
        return resp.status_code < 300
    except requests.RequestException:
        return False


def send_if_due(cfg: dict[str, Any], now: dt.datetime | None = None) -> tuple[str, str]:
    """Der Aufruf aus dem Sync-Workflow. Gibt (Status, Begründung) zurück.

    Status: ``sent`` | ``waiting`` | ``already`` | ``no_topic`` | ``failed``.
    """
    if not topic(cfg):
        return "no_topic", "kein ntfy-Thema gesetzt"
    now_local = (now or dt.datetime.now(dt.timezone.utc)).astimezone(TZ)
    today = now_local.date()
    has_rec = recovery_present(today)
    ok, why = due(now_local, has_rec, last_sent())
    if not ok:
        return ("already" if why.startswith("heute schon") else "waiting"), why
    title, msg = build_text(cfg, today=today, stale_recovery=not has_rec)
    if not send_push(cfg, title, msg):
        return "failed", "ntfy hat nicht angenommen"
    mark_sent(today)
    return "sent", why


# ---------------------------------------------------------------------------
# Im Lauf nachfassen
# ---------------------------------------------------------------------------

WAIT_INTERVAL_S = 600     # alle 10 Minuten nachsehen
WAIT_FROM = dt.time(5, 0) # erst ab hier lohnt Warten — nachts kommt keine Recovery
WAIT_MAX_ROUNDS = 30      # Sicherheitsnetz: höchstens 5 h


def send_waiting(cfg: dict[str, Any], refresh: Any, *,
                 now_fn: Any = None, sleep_fn: Any = None,
                 interval_s: int = WAIT_INTERVAL_S,
                 max_rounds: int = WAIT_MAX_ROUNDS) -> tuple[str, str]:
    """Wartet der Morgen-Report, im selben Lauf nachfassen statt auf den
    nächsten Zeitplan-Slot zu hoffen.

    Hintergrund (Diagnose 22.10.2026): GitHub verwirft fast alle Slots des
    Morgenfensters — pro Tag kam nur der Lauf um ~06:35 an, der nächste erst
    gegen 11:20. War die Recovery um 06:35 noch nicht da, ging der Report
    Stunden zu spät raus. Jetzt bleibt der Lauf aktiv: alle ``interval_s``
    ``refresh()`` (Whoop nachladen, Tagesplan neu bauen), dann erneut prüfen —
    bis gesendet ist oder ``due()`` zur Frist von selbst sendet.
    """
    import time

    now_fn = now_fn or (lambda: dt.datetime.now(dt.timezone.utc))
    sleep_fn = sleep_fn or time.sleep
    status, why = send_if_due(cfg, now_fn())
    # Nachtläufe (~00:30) warteten sonst 5 h im Leerlauf und hielten die
    # Warteschlange fest (Befund 25.10.2026) — dort sofort aufhören.
    if now_fn().astimezone(TZ).time() < WAIT_FROM:
        return status, why
    rounds = 0
    while status == "waiting" and rounds < max_rounds:
        now_local = now_fn().astimezone(TZ)
        if now_local.time() >= DEADLINE:      # nach der Frist wartet nichts mehr
            break
        sleep_fn(interval_s)
        rounds += 1
        try:
            refresh()
        except Exception as exc:  # noqa: BLE001 – Nachladen darf das Senden nie kippen
            print(f"  Nachladen fehlgeschlagen: {exc}")
        status, why = send_if_due(cfg, now_fn())
    return status, why


# ---------------------------------------------------------------------------
# Übergabe vom Nachtlauf an einen Morgenlauf
# ---------------------------------------------------------------------------

# Länger darf ein Lauf nicht schlafen: Job-Timeout 330 min, Sync und
# Tagesplan davor brauchen ein paar Minuten. Reicht ein Sprung nicht bis
# WAIT_FROM, stößt der angestoßene Lauf den nächsten an (Kette).
HANDOFF_MAX_S = 5 * 3600
HANDOFF_FROM = dt.time(18, 0)   # ab hier übernimmt der Abend-/Nachtlauf
# 21:00 war zu spät: in der Nacht zum 04.12.2026 kam zwischen 21 und 05 Uhr
# kein Lauf an (nur 19:05) — die Kette hielt bloß, weil zufällig ein
# Morgenslot durchkam. Die Läufe gegen 18–19 Uhr kommen dagegen zuverlässig.


def handoff_wait_s(now: dt.datetime, sent: dt.date | None) -> int | None:
    """Sekunden, die ein Abend- oder Nachtlauf schlafen soll, bevor er einen
    frischen Lauf anstößt — oder ``None`` (tagsüber, schon gesendet).

    Hintergrund (Befund KW 48, 23.–27.11.2026): GitHub hat an fünf von sieben
    Tagen **jeden** Slot des Morgenfensters verworfen; der Morgen-Report ging
    erst gegen 15:45 raus. Läufe per ``workflow_dispatch`` verwirft GitHub
    nicht. Ein Lauf zwischen ``HANDOFF_FROM`` und ``WAIT_FROM`` schläft daher
    bis ``WAIT_FROM`` — höchstens ``HANDOFF_MAX_S`` am Stück — und stößt dann
    einen neuen Lauf an. Kommt der vor ``WAIT_FROM`` an, springt er erneut;
    danach fasst er wie gewohnt nach (``send_waiting``).

    Erste Fassung (29.11.) übergab nur nach Mitternacht; in der Nacht zum
    30.11. kam der letzte Lauf um 23:39 an, danach keiner mehr. Zweite
    Fassung ab 21:00; seit 06.12. ab 18:00 (siehe ``HANDOFF_FROM``).
    """
    now_local = now.astimezone(TZ)
    t = now_local.time()
    if WAIT_FROM <= t < HANDOFF_FROM:
        return None                          # tagsüber: normaler Betrieb
    day = now_local.date() if t < WAIT_FROM else now_local.date() + dt.timedelta(days=1)
    if sent == day:
        return None                          # für diesen Morgen schon gesendet
    target = dt.datetime.combine(day, WAIT_FROM, tzinfo=TZ)
    wait = int((target - now_local).total_seconds())
    return min(wait, HANDOFF_MAX_S) if wait > 0 else None
