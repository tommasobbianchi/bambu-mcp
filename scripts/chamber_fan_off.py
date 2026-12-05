#!/usr/bin/env python3
"""Turn the chamber fan off when a print ends (P1S, X1C, X1E ...).

Bambu printers can leave the chamber fan spinning after FINISH/FAILED. This watches the
printers through bambu_mcp (Pygmy first, direct MQTT if Pygmy is down: BAMBU_BACKEND) and,
once a print ends, sends `M106 P3 S0`, then checks the fan really stopped and retries.
It never touches a printer that is printing, paused or preparing.

  chamber_fan_off.py                 # watch forever (default: every printer with a chamber fan)
  chamber_fan_off.py --once          # check now, act if needed, exit
  chamber_fan_off.py --dry-run       # log what it would do, send nothing
  chamber_fan_off.py -p p1s --delay 120   # only the P1S, wait 2 min after the end first

Run it as a service on the machine that hosts bambu_mcp (systemd --user):
  [Service] ExecStart=/usr/bin/python3 %h/projects/bambu_mcp/scripts/chamber_fan_off.py
            Restart=always
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bambu_mcp import mqtt as M  # noqa: E402

log = logging.getLogger("chamber_fan_off")

ACTIVE = {"RUNNING", "PAUSE", "PREPARE", "SLICING"}
ENDED = {"FINISH", "FAILED"}
# Serial prefixes of Bambu models that have a chamber fan (P1S, X1C, X1E). A1/A1 mini have none
# (they report 0), so they are skipped unless named with --printers.
CHAMBER_FAN_PREFIXES = ("01P", "00M", "03W")
GCODE_OFF = "M106 P3 S0"


def chamber_pct(pr: dict) -> Optional[int]:
    """Chamber fan speed 0-100 from either a Pygmy-relayed state or a raw MQTT report; None if unknown."""
    fans = pr.get("_pygmy_fans")
    if isinstance(fans, dict) and isinstance(fans.get("chamber"), (int, float)):
        return int(fans["chamber"])
    try:
        return round(int(pr["big_fan2_speed"]) * 100 / 15)
    except (KeyError, TypeError, ValueError):
        return None


class FanGuard:
    def __init__(self, svc, names: list[str], delay: float = 0.0, verify_s: float = 6.0,
                 retries: int = 3, dry_run: bool = False, catch_up: bool = True):
        self.svc, self.names = svc, names
        self.delay, self.verify_s, self.retries = delay, verify_s, retries
        self.dry_run, self.catch_up = dry_run, catch_up
        self.prev: dict[str, Optional[str]] = {}
        self.pending: dict[str, dict] = {}

    def _read(self, name: str) -> tuple[Optional[str], Optional[int]]:
        c = self.svc.conn(name)
        c.ensure()
        pr = (c.state() or {}).get("print", {})
        return pr.get("gcode_state"), chamber_pct(pr)

    def step(self, name: str, now: float) -> None:
        try:
            state, fan = self._read(name)
        except Exception as e:  # printer or Pygmy unreachable: try again next round
            log.warning("%s: unreadable (%s)", name, e)
            return
        prev, self.prev[name] = self.prev.get(name), state
        if state in ACTIVE:
            if self.pending.pop(name, None):
                log.info("%s: printing again, fan job cancelled", name)
            return
        first = name not in self.pending and prev is None
        ended_now = prev in ACTIVE and state in ENDED | {"IDLE"}
        catch_up = first and self.catch_up and state in ENDED and fan
        if (ended_now or catch_up) and name not in self.pending:
            log.info("%s: print ended (%s), chamber fan at %s%%", name, state, fan)
            self.pending[name] = {"due": now + self.delay, "tries": 0}
        job = self.pending.get(name)
        if not job or now < job["due"]:
            return
        if fan == 0:
            log.info("%s: chamber fan is off", name)
            del self.pending[name]
        elif job["tries"] >= self.retries:
            log.error("%s: chamber fan still %s%% after %d tries, giving up", name, fan, job["tries"])
            del self.pending[name]
        else:
            job["tries"] += 1
            job["due"] = now + self.verify_s
            res = self.svc.command(name, M.gcode_line_payload(GCODE_OFF), self.dry_run)
            log.info("%s: %s sent (try %d, fan %s%%)%s", name, GCODE_OFF, job["tries"], fan,
                     " [dry-run]" if res.get("dry_run") else "")
            if self.dry_run:
                del self.pending[name]


def default_printers(svc) -> list[str]:
    return [n for n, p in svc.printers.items() if str(p.serial).upper().startswith(CHAMBER_FAN_PREFIXES)]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--printers", help="comma list of printer names (default: those with a chamber fan)")
    ap.add_argument("--delay", type=float, default=0, help="seconds to wait after the print ends (default 0)")
    ap.add_argument("--interval", type=float, default=5, help="poll period, seconds (default 5)")
    ap.add_argument("--retries", type=int, default=3, help="max M106 sends per print end (default 3)")
    ap.add_argument("--no-catch-up", action="store_true",
                    help="ignore a fan already running on a finished print when the script starts")
    ap.add_argument("--once", action="store_true", help="check once (waits for --delay) and exit")
    ap.add_argument("--dry-run", action="store_true", help="log only, send nothing")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    from bambu_mcp import server
    svc = server.svc()
    names = [n.strip() for n in a.printers.split(",")] if a.printers else default_printers(svc)
    unknown = [n for n in names if n not in svc.printers]
    if unknown or not names:
        log.error("no usable printers (unknown: %s; known: %s)", unknown, sorted(svc.printers))
        return 2
    g = FanGuard(svc, names, a.delay, retries=a.retries, dry_run=a.dry_run, catch_up=not a.no_catch_up)
    log.info("watching %s (delay %ss, dry-run %s)", names, a.delay, a.dry_run)
    while True:
        now = time.monotonic()
        for n in names:
            g.step(n, now)
        if a.once and not g.pending:
            return 0
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
