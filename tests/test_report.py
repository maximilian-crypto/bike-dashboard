"""Tests für den Morgen-Report (bikedash/report.py).

Kern: der Push geht genau einmal pro Tag raus, sobald die heutige Whoop-
Recovery da ist, spätestens zur Frist — und nie vor dem frühesten Zeitpunkt.
Ohne Netzwerk: ntfy wird durch einen Stub ersetzt, Wetter bleibt aus (keine
Heimat-Koordinaten).
"""

from __future__ import annotations

import datetime as dt

from bikedash import report, store, zwift

from .helpers import recovery, ride

CFG = {"report": {"ntfy_topic": "max-test-topic"}}


def _local(h: int, m: int = 0, day: dt.date = dt.date(2026, 9, 18)) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(h, m), tzinfo=report.TZ)


def _seed(today: dt.date, with_today_recovery: bool = True) -> None:
    rides = [ride(100 + i, dt.datetime.combine(today - dt.timedelta(days=i * 2 + 1), dt.time(9)))
             for i in range(8)]
    store.upsert_strava_activities(rides)
    store.set_state("whoop_max_hr", "197")
    recs = [recovery(10 + i, today - dt.timedelta(days=i), 70.0) for i in range(1, 6)]
    if with_today_recovery:
        recs.append(recovery(1, today, 74.0))
    store.upsert_whoop_recovery(recs)


# --- Entscheidung „fällig?" (rein) ------------------------------------------

def test_due_sends_as_soon_as_recovery_is_there():
    ok, why = report.due(_local(7, 10), has_recovery=True, sent=None)
    assert ok and "Recovery" in why


def test_due_waits_without_recovery_before_deadline():
    ok, why = report.due(_local(8, 30), has_recovery=False, sent=None)
    assert not ok and "wartet" in why


def test_due_fires_at_deadline_even_without_recovery():
    ok, why = report.due(_local(10, 0), has_recovery=False, sent=None)
    assert ok and "Frist" in why


def test_due_never_before_earliest():
    ok, _ = report.due(_local(5, 45), has_recovery=True, sent=None)
    assert not ok


def test_due_only_once_per_day():
    today = dt.date(2026, 9, 18)
    ok, why = report.due(_local(9, 0, today), has_recovery=True, sent=today)
    assert not ok and "schon gesendet" in why
    # Gestern gesendet zählt nicht.
    ok, _ = report.due(_local(9, 0, today), has_recovery=True, sent=today - dt.timedelta(days=1))
    assert ok


# --- Datenbank-Seite ----------------------------------------------------------

def test_recovery_present_matches_today_only():
    today = dt.date(2026, 9, 18)
    _seed(today, with_today_recovery=False)
    assert not report.recovery_present(today)
    store.upsert_whoop_recovery([recovery(1, today, 74.0)])
    assert report.recovery_present(today)


def test_recovery_present_when_cycle_started_last_evening():
    # Eingeschlafen 23:10 deutscher Zeit -> Zyklus (und Spalte date) von gestern,
    # die Recovery wurde aber heute Morgen um 07:05 berechnet. Genau so sah es
    # am 27.09. aus: Empfehlung mit 93 %, Report meldete „Recovery fehlt noch“.
    today = dt.date(2026, 9, 18)
    _seed(today, with_today_recovery=False)
    row = recovery(2, today - dt.timedelta(days=1), 93.0)
    row["raw_json"] = '{"created_at": "2026-09-18T05:05:00.000Z", "score_state": "SCORED"}'
    store.upsert_whoop_recovery([row])
    assert report.recovery_present(today)
    assert not report.recovery_present(today + dt.timedelta(days=1))


def test_mark_and_last_sent_roundtrip():
    assert report.last_sent() is None
    report.mark_sent(dt.date(2026, 9, 18))
    assert report.last_sent() == dt.date(2026, 9, 18)


# --- Text ---------------------------------------------------------------------

def test_first_line_carries_the_decision(monkeypatch):
    monkeypatch.setenv("ATHLETE_FTP", "170")
    today = dt.date(2026, 9, 18)
    _seed(today)
    zwift.remember(zwift.PushResult("sent", name="Bikedash 18-09 Grundlage Z2 89min",
                                    date=today.isoformat()))
    title, msg = report.build_text(CFG, today=today)
    assert title.startswith("Heute: ")
    lines = msg.splitlines()
    if "Ruhetag" in title:
        assert lines[0].startswith("Erhol dich")
        return
    assert " min" in title and " W" in title
    assert "Trittfrequenz" in lines[0] and " W" in lines[0]
    assert any(l.startswith("Zwift: Workout liegt bereit") for l in lines)
    assert any(l.startswith("Recovery 74 %") for l in lines)
    assert any(l.startswith("Woche:") for l in lines)
    # Titel muss als HTTP-Header durchgehen.
    title.encode("latin-1")


def test_stale_recovery_is_said_out_loud():
    today = dt.date(2026, 9, 18)
    _seed(today, with_today_recovery=False)
    _, msg = report.build_text(CFG, today=today, stale_recovery=True)
    assert msg.splitlines()[0].startswith("Whoop-Recovery von heute fehlt noch")


def test_zwift_line_only_for_today(monkeypatch):
    monkeypatch.setenv("ATHLETE_FTP", "170")
    today = dt.date(2026, 9, 18)
    _seed(today)
    zwift.remember(zwift.PushResult("sent", name="x", date="2026-09-17"))   # gestern
    _, msg = report.build_text(CFG, today=today)
    assert "Zwift" not in msg


# --- Senden -------------------------------------------------------------------

def test_send_if_due_sends_once_and_marks(monkeypatch):
    today = dt.date(2026, 9, 18)
    _seed(today)
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(report, "send_push", lambda cfg, t, m: sent.append((t, m)) or True)

    now = _local(7, 30, today).astimezone(dt.timezone.utc)
    status, why = report.send_if_due(CFG, now=now)
    assert status == "sent" and len(sent) == 1
    assert report.last_sent() == today

    status, _ = report.send_if_due(CFG, now=now + dt.timedelta(minutes=30))
    assert status == "already" and len(sent) == 1


def test_send_if_due_waits_then_fires_at_deadline(monkeypatch):
    today = dt.date(2026, 9, 18)
    _seed(today, with_today_recovery=False)
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(report, "send_push", lambda cfg, t, m: sent.append((t, m)) or True)

    status, _ = report.send_if_due(CFG, now=_local(8, 0, today).astimezone(dt.timezone.utc))
    assert status == "waiting" and not sent
    status, _ = report.send_if_due(CFG, now=_local(10, 5, today).astimezone(dt.timezone.utc))
    assert status == "sent" and len(sent) == 1
    assert "fehlt noch" in sent[0][1]


def test_send_if_due_without_topic():
    status, _ = report.send_if_due({}, now=_local(9).astimezone(dt.timezone.utc))
    assert status == "no_topic"


def test_failed_push_does_not_mark_sent(monkeypatch):
    today = dt.date(2026, 9, 18)
    _seed(today)
    monkeypatch.setattr(report, "send_push", lambda cfg, t, m: False)
    status, _ = report.send_if_due(CFG, now=_local(8, 0, today).astimezone(dt.timezone.utc))
    assert status == "failed" and report.last_sent() is None


def test_send_push_sets_click_header(monkeypatch):
    seen = {}

    class _R:
        status_code = 200

    def _post(url, data, headers, timeout):
        seen.update(url=url, headers=headers)
        return _R()

    monkeypatch.setattr(report.requests, "post", _post)
    cfg = {"report": {"ntfy_topic": "t0pic", "dashboard_url": "https://x.streamlit.app"}}
    assert report.send_push(cfg, "Heute: Grundlage Z2 · 89 min", "hallo")
    assert seen["url"] == "https://ntfy.sh/t0pic"
    assert seen["headers"]["Click"] == "https://x.streamlit.app"
    assert not report.send_push({"report": {"ntfy_topic": "DEIN_NTFY_THEMA"}}, "t", "m")


# --- Nachfassen im selben Lauf (Diagnose 22.10.2026) ------------------------

def _clock(start):
    """Uhr, die bei jedem sleep() vorrückt — ohne echtes Warten."""
    state = {"now": start}
    return (lambda: state["now"]), (lambda s: state.__setitem__("now", state["now"] + dt.timedelta(seconds=s)))


def test_send_waiting_retries_until_recovery_arrives(monkeypatch):
    start = dt.datetime(2026, 10, 22, 4, 36, tzinfo=dt.timezone.utc)   # 06:36 MESZ
    now_fn, sleep_fn = _clock(start)
    calls = {"refresh": 0}
    answers = iter([("waiting", "wartet"), ("waiting", "wartet"), ("sent", "Recovery da")])
    monkeypatch.setattr(report, "send_if_due", lambda cfg, now=None: next(answers))

    def refresh():
        calls["refresh"] += 1

    status, _ = report.send_waiting({}, refresh, now_fn=now_fn, sleep_fn=sleep_fn)
    assert status == "sent" and calls["refresh"] == 2
    assert now_fn() == start + dt.timedelta(minutes=20)


def test_send_waiting_stops_at_deadline_and_survives_refresh_errors(monkeypatch):
    start = dt.datetime(2026, 10, 22, 7, 45, tzinfo=dt.timezone.utc)   # 09:45 MESZ
    now_fn, sleep_fn = _clock(start)
    seen = []

    def fake_due(cfg, now=None):
        seen.append(now)
        # ab 10:00 deutscher Zeit sendet die echte due()-Logik von selbst
        return ("sent", "Frist") if now.astimezone(report.TZ).time() >= report.DEADLINE \
            else ("waiting", "wartet")
    monkeypatch.setattr(report, "send_if_due", fake_due)

    def boom():
        raise RuntimeError("Whoop down")

    status, _ = report.send_waiting({}, boom, now_fn=now_fn, sleep_fn=sleep_fn)
    assert status == "sent" and len(seen) == 3    # 09:45, 09:55, 10:05


def test_send_waiting_does_nothing_when_not_waiting(monkeypatch):
    monkeypatch.setattr(report, "send_if_due", lambda cfg, now=None: ("already", "heute schon"))
    slept = []
    status, _ = report.send_waiting({}, lambda: None, sleep_fn=slept.append)
    assert status == "already" and slept == []


def test_send_waiting_does_not_idle_through_the_night(monkeypatch):
    """Befund 25.10.2026: der Lauf um ~00:30 wartete 5 h, weil vor 06:00 nie
    gesendet wird. Vor WAIT_FROM wird gar nicht gewartet."""
    start = dt.datetime(2026, 10, 24, 22, 26, tzinfo=dt.timezone.utc)   # 00:26 MESZ
    now_fn, sleep_fn = _clock(start)
    monkeypatch.setattr(report, "send_if_due",
                        lambda cfg, now=None: ("waiting", "vor 06:00 Uhr wird nicht gesendet"))
    slept = []
    status, _ = report.send_waiting({}, lambda: None, now_fn=now_fn,
                                    sleep_fn=lambda s: slept.append(s))
    assert status == "waiting" and slept == []


# --- Übergabe Nachtlauf → Morgenlauf -----------------------------------------

def _utc(y, m, d, hh, mm):
    return dt.datetime(y, m, d, hh, mm, tzinfo=dt.timezone.utc)


def test_handoff_night_run_sleeps_until_wait_from():
    # 01:13 UTC im Winter = 02:13 deutscher Zeit → bis 05:00 sind es 167 min.
    wait = report.handoff_wait_s(_utc(2026, 11, 24, 1, 13), dt.date(2026, 11, 23))
    assert wait == 167 * 60


def test_handoff_not_during_the_day():
    assert report.handoff_wait_s(_utc(2026, 11, 24, 6, 30), None) is None     # 07:30 DE
    assert report.handoff_wait_s(_utc(2026, 11, 24, 13, 0), None) is None     # 14:00 DE
    assert report.handoff_wait_s(_utc(2026, 11, 24, 16, 30), None) is None    # 17:30 DE


def test_handoff_starts_with_early_evening_run():
    # Befund 04.12.: letzter Lauf 18:05 UTC = 19:05 DE, danach keiner bis morgens.
    assert report.handoff_wait_s(_utc(2026, 12, 3, 18, 5), dt.date(2026, 12, 3)) == 5 * 3600


def test_handoff_late_evening_chains_in_hops():
    # Befund 30.11.: letzter Lauf 22:39 UTC = 23:39 DE, danach keiner mehr.
    # Bis 05:00 sind es 5 h 21 min → erster Sprung 5 h, der nächste Lauf
    # (04:39 DE) springt die restlichen 21 min.
    assert report.handoff_wait_s(_utc(2026, 11, 29, 22, 39), dt.date(2026, 11, 29)) == 5 * 3600
    assert report.handoff_wait_s(_utc(2026, 11, 30, 3, 39), dt.date(2026, 11, 29)) == 21 * 60
    # 21:37 UTC = 22:37 DE: ebenfalls erster Sprung 5 h
    assert report.handoff_wait_s(_utc(2026, 11, 24, 21, 37), None) == 5 * 3600


def test_handoff_not_when_already_sent_today():
    assert report.handoff_wait_s(_utc(2026, 11, 24, 1, 13), dt.date(2026, 11, 24)) is None


def test_handoff_never_longer_than_job_allows():
    # 23:05 UTC = 00:05 DE → 4 h 55 min
    assert report.handoff_wait_s(_utc(2026, 11, 23, 23, 5), None) == 295 * 60
    # Abend vor einem schon gesendeten Morgen: nichts (Marker = Zieltag)
    assert report.handoff_wait_s(_utc(2026, 11, 23, 21, 0), dt.date(2026, 11, 24)) is None
    # Sommerzeit: 22:30 UTC = 00:30 DE → 4,5 h, ok; Grenze bleibt HANDOFF_MAX_S
    assert report.handoff_wait_s(_utc(2026, 6, 23, 22, 30), None) == 270 * 60
    assert report.HANDOFF_MAX_S <= 5 * 3600
