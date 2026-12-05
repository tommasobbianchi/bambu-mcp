"""Relay backend: talk to the Pygmy server (JSON-RPC over HTTP) instead of opening our own MQTT session.

`PygmyConn` is a look-alike of `mqtt.PrinterConn` (ensure/pushall/state/age/send_command/last_reply), so
service.py, jobs.py, `mqtt.summarize/preflight` and the print watcher run unchanged on top of it.
`AutoConn` prefers Pygmy and falls back to direct MQTT when the Pygmy SERVER is absent, then re-aligns on
Pygmy when it is back (the direct session is closed first so the two never fight for the printer).
See docs/PYGMY-RELAY-MAP.md.
"""
from __future__ import annotations

import errno
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from .config import Printer, scrub
from .mqtt import PrinterError

STATUS_TTL_S = 2.0     # cache of Pygmy `status` (the watcher polls every few seconds)
HEALTH_TTL_S = 8.0     # how long a "Pygmy is up/down" verdict is trusted
PROBE_TIMEOUT_S = 3.0


class PygmyDown(PrinterError):
    """The Pygmy SERVER is absent: refused, unreachable, timeout, 502/503/504.
    sent=True means the request may already have reached it (never replay a command in that case)."""

    def __init__(self, msg: str, sent: bool = False):
        super().__init__(msg)
        self.sent = sent


def _sent(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionRefusedError, socket.gaierror)):
        return False
    return not (isinstance(exc, OSError) and exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH))


class PygmyClient:
    def __init__(self, url: str, token: str, urlopen: Optional[Callable] = None):
        self.url, self.token = url.rstrip("/"), token
        self._open = urlopen or urllib.request.urlopen

    def _request(self, req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        try:
            with self._open(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            body = e.read()[:400]
            if e.code in (502, 503, 504):
                raise PygmyDown(f"pygmy HTTP {e.code}", sent=True) from None
            return e.code, body
        except urllib.error.URLError as e:
            raise PygmyDown(scrub(f"pygmy unreachable: {e.reason}"), sent=_sent(e.reason)) from None
        except (socket.timeout, TimeoutError):
            raise PygmyDown("pygmy timeout", sent=True) from None
        except OSError as e:
            raise PygmyDown(scrub(f"pygmy connection error: {e}"), sent=_sent(e)) from None

    def _auth(self, extra: Optional[dict] = None) -> dict:
        return {"Authorization": "Bearer " + self.token, **(extra or {})}

    def call(self, tool: str, args: dict, timeout: float = 30.0) -> dict:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": tool, "arguments": args}}).encode()
        req = urllib.request.Request(self.url + "/", data=body, method="POST",
                                     headers=self._auth({"Content-Type": "application/json"}))
        code, raw = self._request(req, timeout)
        if code in (401, 403):
            raise PrinterError(f"pygmy refused the key (HTTP {code}): check ~/.config/bambu_mcp/pygmy.json")
        if code != 200:
            raise PrinterError(f"pygmy HTTP {code}")
        try:
            r = json.loads(raw)
        except ValueError:
            raise PrinterError("pygmy sent a reply that is not JSON") from None
        if "error" in r:
            raise PrinterError(scrub(f"pygmy {tool}: {(r['error'] or {}).get('message')}"))
        res = r.get("result") or {}
        texts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
        if res.get("isError"):
            raise PrinterError(scrub(f"pygmy {tool}: {' '.join(texts)[:500]}"))
        for t in texts:
            try:
                d = json.loads(t)
            except ValueError:
                continue
            if isinstance(d, dict):
                return d
        return {"text": "\n".join(texts)}

    def upload(self, remote_name: str, data: bytes, timeout: float = 300.0) -> dict:
        req = urllib.request.Request(f"{self.url}/upload/{remote_name}", data=data, method="PUT",
                                     headers=self._auth({"Content-Type": "application/octet-stream"}))
        code, raw = self._request(req, timeout)
        if code in (401, 403):
            raise PrinterError(f"pygmy refused the key (HTTP {code}): check ~/.config/bambu_mcp/pygmy.json")
        try:
            d = json.loads(raw)
        except ValueError:
            d = {}
        if code != 200:
            raise PrinterError(scrub(f"pygmy refused the file (HTTP {code}): {d.get('errore') or raw[:200]!r}"))
        return d

    def ping(self) -> None:
        self.call("list_printers", {}, timeout=PROBE_TIMEOUT_S)


def to_raw(s: dict) -> dict:
    """Pygmy `status` -> the raw `{"print": {...}}` shape that mqtt.summarize/preflight/trays_of read."""
    t = s.get("temperatures") or {}
    prog = s.get("progress")
    pr = {"gcode_state": s.get("state"), "subtask_name": s.get("subtask_name"),
          "mc_percent": int(prog) if isinstance(prog, (int, float)) else None,
          "mc_remaining_time": s.get("remaining_time"), "layer_num": s.get("layer_num"),
          "total_layer_num": s.get("total_layers"),
          "nozzle_temper": t.get("nozzle"), "nozzle_target_temper": t.get("nozzle_target"),
          "bed_temper": t.get("bed"), "bed_target_temper": t.get("bed_target"),
          "print_error": s.get("print_error"), "stg_cur": s.get("stage"),
          "hms": list(s.get("attention") or []), "ams_status": s.get("ams_status"),
          "_pygmy_fans": s.get("fans")}
    units: dict[int, dict] = {}
    for tr in s.get("ams") or []:
        idx = tr.get("index")
        if not isinstance(idx, int) or not 0 <= idx <= 15:
            continue  # external spool and anything outside the 4x4 AMS index space
        uid, sid = divmod(idx, 4)
        units.setdefault(uid, {"id": str(uid), "tray": []})["tray"].append(
            {"id": str(sid), "tray_type": tr.get("material"), "tray_color": tr.get("color"),
             "tray_sub_brands": tr.get("name")})
    for u in s.get("ams_units") or []:
        name = str(u.get("unit") or "")
        if len(name) == 1 and name.isalpha() and (ord(name.upper()) - 65) in units:
            units[ord(name.upper()) - 65].update(humidity=u.get("humidity"), temp=u.get("temp"))
    pr["ams"] = {"ams": [units[k] for k in sorted(units)]}
    ext = s.get("external_spool") or {}
    if ext.get("state"):  # the spool on the back of the printer; tray 254 in the Bambu protocol
        pr["vt_tray"] = {"tray_type": ext.get("state"), "tray_color": str(ext.get("color") or "").lstrip("#")}
    return {"print": pr}


class PygmyConn:
    mode = "pygmy"

    def __init__(self, alias: str, printer: Printer, client: PygmyClient):
        self.alias, self.p, self.c = alias, printer, client
        self._lock = threading.RLock()
        self._status: dict = {}
        self._raw: dict = {}
        self._at = 0.0
        self.last_reply: dict = {}

    @staticmethod
    def _key() -> str:
        return "bmcp-" + uuid.uuid4().hex

    def refresh(self, force: bool = False) -> None:
        with self._lock:
            if not force and self._raw and time.time() - self._at < STATUS_TTL_S:
                return
            s = self.c.call("status", {"printer": self.alias})
            self._status, self._raw, self._at = s, to_raw(s), time.time()

    # ---- PrinterConn look-alike
    def ensure(self, timeout: float = 15.0) -> None:
        self.refresh(force=True)  # does not raise when Pygmy lost its link: status then carries link=False

    @property
    def link(self) -> bool:
        """Does Pygmy currently have a live session with the printer?"""
        return bool(self._status.get("connected"))

    def pushall(self) -> None:
        return None  # Pygmy keeps its own session fresh

    def state(self) -> dict:
        self.refresh()
        return self._raw

    def age(self) -> Optional[float]:
        return time.time() - self._at if self._at else None

    def close(self) -> None:
        return None

    def send_command(self, payload: dict) -> None:
        body = next((v for v in payload.values() if isinstance(v, dict) and "command" in v), None)
        if body is None:
            raise PrinterError("relay: payload without a command")
        cmd, a = body["command"], {"printer": self.alias}
        if cmd in ("pause", "resume"):
            self.c.call(cmd, {**a, "idempotency_key": self._key()})
        elif cmd == "stop":
            tok = self._token(self.c.call("prepare_stop", a))
            self.c.call("confirm_stop", {**a, "token": tok, "idempotency_key": self._key()})
        elif cmd == "gcode_line":
            tok = self._token(self.c.call("prepare_gcode", {**a, "gcode": str(body.get("param", "")).rstrip("\n")}))
            self.c.call("confirm_gcode", {**a, "token": tok, "idempotency_key": self._key()})
        elif cmd == "ledctrl":
            self.refresh(force=True)
            names = [x.get("name") for x in self._status.get("lights") or []]
            args = {**a, "on": body.get("led_mode") == "on"}
            if body.get("led_node") in names:
                args["light"] = body["led_node"]
            self.c.call("set_light", args)
        elif cmd == "print_speed":
            self.c.call("set_print_speed", {**a, "level": int(body["param"]), "idempotency_key": self._key()})
        else:
            raise PrinterError(f"relay: command {cmd!r} is not supported through Pygmy")
        self.last_reply = {"command": cmd, "result": "success"}

    @staticmethod
    def _token(d: dict) -> str:
        tok = d.get("confirm_token")
        if not tok:
            raise PrinterError("pygmy gave no confirm_token")
        return tok

    # ---- print start (two-step, confirmed by the user on the plate photo)
    def slot_for(self, trays: Optional[list[int]]) -> Optional[str]:
        if trays == [254]:
            return "external"
        if trays and len(trays) == 1:
            for tr in self._status.get("ams") or []:
                if tr.get("index") == trays[0]:
                    return tr.get("slot")
        return None

    def upload_and_prepare(self, path: Path, remote_name: str, trays: Optional[list[int]]) -> dict:
        up = self.c.upload(remote_name, Path(path).read_bytes())
        return self.prepare(up["file_id"], trays)

    def prepare(self, file_id: int, trays: Optional[list[int]] = None, slot: Optional[str] = None) -> dict:
        args: dict[str, Any] = {"printer": self.alias, "file_id": int(file_id)}
        slot = slot or self.slot_for(trays)
        if slot:
            args["slot"] = slot
        try:
            r = self.c.call("prepare_print_start", args, timeout=60)
        except PrinterError as e:
            if "plate" in str(e).lower() or "piatto" in str(e).lower():
                raise PrinterError(f"{e} -- declare the plate that is mounted with set_plate(printer, plate)") from e
            raise
        return {"file_id": int(file_id), "confirm_token": r.get("confirm_token"),
                "expires_in_s": r.get("expires_in_s"), "summary": r.get("summary"),
                "photo_url": r.get("photo_url"), "slot": slot}

    def confirm_start(self, token: str) -> dict:
        return self.c.call("confirm_print_start", {"printer": self.alias, "token": token,
                                                   "idempotency_key": self._key()}, timeout=90)

    def set_plate(self, plate: str) -> dict:
        return self.c.call("set_plate", {"printer": self.alias, "plate": plate, "idempotency_key": self._key()})

    def prepare_answer(self, code: str, action: int) -> dict:
        r = self.c.call("prepare_answer", {"printer": self.alias, "code": code, "action": int(action)})
        return {"confirm_token": r.get("confirm_token"), "expires_in_s": r.get("expires_in_s"),
                "summary": r.get("summary")}

    def confirm_answer(self, token: str) -> dict:
        return self.c.call("confirm_answer", {"printer": self.alias, "token": token, "idempotency_key": self._key()})


def _log(msg: str) -> None:
    print(f"[bambu_mcp] {msg}", file=sys.stderr, flush=True)


class AutoConn:
    """Prefers Pygmy; direct MQTT only while the Pygmy server is absent. strict=True: Pygmy only."""

    def __init__(self, alias: str, printer: Printer, client: Optional[PygmyClient],
                 direct_factory: Callable[[], Any], strict: bool = False):
        self.alias, self.p, self.strict = alias, printer, strict
        self._client = client
        self._pygmy = PygmyConn(alias, printer, client) if client else None
        self._direct_factory = direct_factory
        self._direct = None
        self._lock = threading.RLock()
        self._up: Optional[bool] = None
        self._checked = 0.0

    # ---- which side is live
    def _set_up(self, up: bool, why: str = "") -> None:
        with self._lock:
            before, self._up, self._checked = self._up, up, time.time()
            if before is None and up:
                return
            if up and before is False:
                if self._direct is not None:  # free the printer's MQTT slot for Pygmy
                    try:
                        self._direct.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self._direct = None
                _log(f"{self.alias}: Pygmy is back, direct MQTT session closed")
            elif not up and before is not False:
                _log(f"{self.alias}: Pygmy server absent ({why}); using direct MQTT")

    def _pick(self) -> bool:
        if self._pygmy is None:
            return False
        if self.strict:
            return True
        with self._lock:
            if self._up is not None and time.time() - self._checked < HEALTH_TTL_S:
                return self._up
            try:
                self._client.ping()
                self._set_up(True)
            except PygmyDown as e:
                self._set_up(False, str(e))
            except PrinterError:
                self._set_up(True)  # it answered (e.g. wrong key): not absent, the real call reports it
            return bool(self._up)

    @property
    def mode(self) -> str:
        return "pygmy" if self._pick() else "direct"

    @property
    def link(self) -> bool:
        return self._pygmy.link if (self._pygmy is not None and self._up is not False) else True

    def _get_direct(self):
        with self._lock:
            if self._direct is None:
                self._direct = self._direct_factory()
            return self._direct

    def _cur(self):
        return self._pygmy if (self._pygmy is not None and self._up is not False) else self._get_direct()

    def _do(self, method: str, *a, replay_if_sent: bool = True):
        if self._pick():
            try:
                return getattr(self._pygmy, method)(*a)
            except PygmyDown as e:
                self._set_up(False, str(e))
                if self.strict:
                    raise
                if e.sent and not replay_if_sent:
                    raise PrinterError(f"{self.alias}: Pygmy dropped while a command was in flight; not replayed "
                                       f"on direct MQTT to avoid a double command ({e})") from None
        d = self._get_direct()
        if method != "ensure":
            d.ensure()
        return getattr(d, method)(*a)

    # ---- PrinterConn look-alike
    def ensure(self, timeout: float = 15.0) -> None:
        return self._do("ensure", timeout)

    def pushall(self) -> None:
        return self._do("pushall")

    def state(self) -> dict:
        return self._do("state")

    def age(self) -> Optional[float]:
        return self._cur().age()

    def send_command(self, payload: dict) -> None:
        return self._do("send_command", payload, replay_if_sent=False)

    def close(self) -> None:
        if self._direct is not None:
            self._direct.close()

    @property
    def last_reply(self) -> dict:
        c = self._direct if (self._direct is not None and self._up is False) else self._pygmy
        return (c or self._get_direct()).last_reply

    @last_reply.setter
    def last_reply(self, v: dict) -> None:
        for c in (self._direct, self._pygmy):
            if c is not None:
                c.last_reply = v

    # ---- Pygmy-only print start
    @property
    def relay(self) -> PygmyConn:
        if self._pygmy is None:
            raise PrinterError("Pygmy is not configured")
        return self._pygmy
