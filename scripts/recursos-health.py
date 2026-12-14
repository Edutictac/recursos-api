#!/usr/bin/env python3
"""Vigilància del Banc de recursos (timer recursos-health, cada 30 minuts).

Avisa per Telegram (scripts/telegram-alert.sh) quan:
- el servei de comprovació d'enllaços de Gemini no respon;
- la captura nocturna fa més de 26 h que no s'executa (fallada silenciosa);
- la captura troba un recurs publicat que no és educatiu (conversa de Gemini):
  un avís per recurs, només la primera vegada.
Els problemes persistents es repetixen com a molt cada 6 h. Els dilluns, si tot va
bé, envia un «tot OK» com a senyal de vida. --test envia un avís de prova.
"""
import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
CHECK_URL = os.environ.get("RECURSOS_LINK_CHECK_URL", "http://127.0.0.1:8768/check")
CAPTURE_STATE = Path(os.environ.get("RECURSOS_CAPTURE_STATE", "/var/lib/recursos-api/capture-state.json"))
DB = Path(os.environ.get("RECURSOS_DB", "/var/lib/recursos-api/recursos.db"))
STATE = Path(os.environ.get("RECURSOS_HEALTH_STATE", str(Path.home() / ".local/state/recursos-health/state.json")))
REPEAT = timedelta(hours=6)
STALE = timedelta(hours=26)


def now() -> datetime:
    return datetime.now(timezone.utc)


def load(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def send(text: str) -> bool:
    result = subprocess.run([str(HERE / "telegram-alert.sh"), text], timeout=40)
    return result.returncode == 0


def link_check_problem() -> str:
    request = urllib.request.Request(CHECK_URL, data=b"{}", headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(request, timeout=10)
    except urllib.error.HTTPError as exc:
        return "" if exc.code == 422 else f"el servei de comprovació d'enllaços respon {exc.code}"
    except OSError as exc:
        return f"el servei de comprovació d'enllaços no respon ({exc.__class__.__name__}). Revisa: journalctl -u recursos-link-check"
    return ""


def capture_problem(capture: dict) -> str:
    try:
        last = datetime.fromisoformat(capture.get("last_run", ""))
    except ValueError:
        return "no hi ha registre de cap captura nocturna. Revisa: journalctl -u recursos-sync"
    if now() - last > STALE:
        return (f"la captura nocturna no s'executa des de {last.astimezone().strftime('%d-%m %H:%M')}. "
                "Revisa: systemctl list-timers recursos-sync; journalctl -u recursos-sync")
    return ""


def titles(keys: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    try:
        connection = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        for key in keys:
            provider, _, external_id = key.partition(":")
            row = connection.execute("SELECT title, active FROM resources WHERE provider=? AND external_id=?",
                                     (provider, external_id)).fetchone()
            if row and row[1]:
                found[key] = row[0]
        connection.close()
    except sqlite3.Error:
        pass
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test", action="store_true", help="envia un avís de prova i ix")
    args = parser.parse_args()
    if args.test:
        return 0 if send("avís de prova de recursos-health (no cal fer res)") else 1

    state = load(STATE)
    alerted = state.setdefault("alerted", {})
    problems = [p for p in (link_check_problem(), capture_problem(load(CAPTURE_STATE))) if p]
    for problem in problems:
        key = problem.split(".")[0]
        try:
            last = datetime.fromisoformat(alerted.get(key, ""))
        except ValueError:
            last = None
        if last is None or now() - last > REPEAT:
            if send("ERROR, " + problem):
                alerted[key] = now().isoformat()
    # Oblida els problemes resolts perquè tornen a avisar si reapareixen.
    for key in [k for k in alerted if not any(p.split(".")[0] == k for p in problems)]:
        alerted.pop(key)

    capture = load(CAPTURE_STATE)
    failures = capture.get("failures") if isinstance(capture.get("failures"), dict) else {}
    notified = set(state.get("not_resource_notified", []))
    fresh = [k for k, v in failures.items() if isinstance(v, dict) and v.get("not_resource") and k not in notified]
    names = titles(fresh)
    for key in fresh:
        if key not in names:  # ja no està publicat
            notified.add(key)
            continue
        url = failures[key].get("url", "")
        if send(f"«{names[key]}» no és un recurs educatiu: és una conversa de Gemini compartida. "
                f"Revisa'l al Banc i, si cal, oculta'l o avisa el docent. {url}"):
            notified.add(key)
    state["not_resource_notified"] = sorted(notified)

    today = now().astimezone()
    week = today.strftime("%G-W%V")
    if not problems and today.weekday() == 0 and today.hour >= 8 and state.get("weekly_ok") != week:
        if send("tot OK aquesta setmana (comprovació d'enllaços i captura nocturna funcionen)"):
            state["weekly_ok"] = week

    state["last_run"] = now().isoformat()
    STATE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, STATE)
    return 0  # els problemes ja s'han avisat; un error del script el detecta OnFailure


if __name__ == "__main__":
    sys.exit(main())
