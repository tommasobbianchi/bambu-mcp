"""Relay + automatic fallback. No network: a fake Pygmy client and a fake direct connection."""
import pytest

from bambu_mcp import mqtt as M
from bambu_mcp import pygmy_conn as P
from bambu_mcp.mqtt import PrinterError

STATUS = {"connected": True, "state": "FINISH", "subtask_name": "x", "progress": 100.0, "remaining_time": 0,
          "layer_num": 256, "total_layers": 256, "temperatures": {"nozzle": 21.6, "nozzle_target": 0, "bed": 17.8,
          "bed_target": 0}, "print_error": 0, "attention": [], "lights": [{"name": "chamber_light", "on": True}],
          "ams": [{"slot": "B1", "index": 4, "material": "ASA", "color": "FFFFFFFF", "name": "Generic ASA"},
                  {"slot": "B3", "index": 6, "material": "TPU-AMS", "color": "161616FF", "name": "TPU"}],
          "ams_units": [{"unit": "B", "humidity": 4, "temp": 29.5}]}


class FakeClient:
    def __init__(self):
        self.calls, self.down, self.sent, self.ping_ok = [], False, False, False

    def call(self, tool, args, timeout=30.0):
        self.calls.append((tool, args))
        if self.down:
            raise P.PygmyDown("refused", sent=self.sent)
        return {"status": STATUS, "prepare_stop": {"confirm_token": "T"}, "prepare_gcode": {"confirm_token": "G"},
                "prepare_print_start": {"confirm_token": "S", "expires_in_s": 120, "summary": "ok",
                                        "photo_url": "/photo/1"}}.get(tool, {"outcome": "confirmed"})

    def ping(self):
        if self.down and not self.ping_ok:
            raise P.PygmyDown("refused")

    def upload(self, name, data, timeout=300.0):
        return {"file_id": 7}


class FakeDirect:
    def __init__(self):
        self.closed, self.cmds, self.last_reply = False, [], {}

    def ensure(self, timeout=15.0): pass
    def pushall(self): pass
    def state(self): return {"print": {"gcode_state": "IDLE"}}
    def age(self): return 0.1
    def send_command(self, payload): self.cmds.append(payload)
    def close(self): self.closed = True


def auto(client, strict=False):
    d = []
    def factory():
        d.append(FakeDirect()); return d[-1]
    return P.AutoConn("p1s", None, client, factory, strict), d


def test_to_raw_feeds_summarize_and_trays():
    raw = P.to_raw(STATUS)
    s = M.summarize("p1s", raw, 1.0)
    assert s["state"] == "FINISH" and s["progress_pct"] == 100 and s["total_layers"] == 256
    assert {t["tray"]: t["type"] for t in s["ams_trays"]} == {4: "ASA", 6: "TPU-AMS"}
    assert s["ams_units"][0]["humidity"] == 4


def test_preflight_runs_on_relay_state():
    assert M.preflight(P.to_raw(STATUS), [4], "ASA", "FFFFFF") == []
    assert M.preflight(P.to_raw(STATUS), [4], "PLA", None)


def test_commands_translate_to_pygmy_tools():
    c = P.PygmyConn("p1s", None, FakeClient()); cl = c.c
    c.send_command(M.pause_payload()); c.send_command(M.stop_payload())
    c.send_command(M.gcode_line_payload("G28")); c.send_command(M.speed_payload(3))
    c.send_command(M.light_payload(False, "chamber_light"))
    names = [t for t, _ in cl.calls if t != "status"]
    assert names == ["pause", "prepare_stop", "confirm_stop", "prepare_gcode", "confirm_gcode",
                     "set_print_speed", "set_light"]
    assert all(a.get("idempotency_key") for t, a in cl.calls if t in ("pause", "confirm_stop", "set_print_speed"))
    assert dict(cl.calls)["set_light"]["light"] == "chamber_light"
    with pytest.raises(PrinterError):
        c.send_command(M.project_file_payload(subtask_name="a", remote_file="a.3mf", md5="m", trays=[0], style="p1"))


def test_prefers_pygmy_and_never_opens_direct_while_up():
    a, d = auto(FakeClient())
    assert a.mode == "pygmy"
    a.ensure(); a.state(); a.send_command(M.pause_payload())
    assert d == []


def test_falls_back_to_direct_when_server_absent_and_realigns():
    cl = FakeClient(); cl.down = True
    a, d = auto(cl)
    assert a.mode == "direct"
    assert a.state()["print"]["gcode_state"] == "IDLE" and len(d) == 1
    a.send_command(M.pause_payload()); assert d[0].cmds
    cl.down = False; a._checked = 0           # next health check sees Pygmy again
    assert a.mode == "pygmy" and d[0].closed   # direct session released for Pygmy
    assert a.state()["print"]["gcode_state"] == "FINISH"


def test_mid_call_loss_retries_reads_but_never_replays_a_sent_command():
    cl = FakeClient(); a, d = auto(cl)
    assert a.mode == "pygmy"
    cl.down, cl.sent, cl.ping_ok = True, True, True              # probe passes, the real call then dies
    assert a.state()["print"]["gcode_state"] == "IDLE"          # read: safe to retry on direct
    cl.down = False; cl.ping_ok = False; a._checked = 0         # Pygmy is back
    assert a.mode == "pygmy" and d[0].closed
    cl.down, cl.sent, cl.ping_ok = True, True, True
    with pytest.raises(PrinterError, match="not replayed"):     # command that may have been delivered
        a.send_command(M.pause_payload())
    cl2 = FakeClient(); a2, d2 = auto(cl2); a2.mode
    cl2.down, cl2.sent, cl2.ping_ok = True, False, True                            # refused before sending: safe to replay
    a2.send_command(M.pause_payload()); assert d2[0].cmds


def test_strict_never_falls_back():
    cl = FakeClient(); cl.down = True
    a, d = auto(cl, strict=True)
    with pytest.raises(P.PygmyDown):
        a.state()
    assert d == []


def test_prepare_picks_slot_from_single_tray():
    c = P.PygmyConn("p1s", None, FakeClient()); c.refresh(force=True)
    r = c.prepare(7, [4])
    assert r["confirm_token"] == "S" and r["slot"] == "B1"
    assert dict(c.c.calls[-1:])["prepare_print_start"]["slot"] == "B1"


# ---- imported from Pygmy 8ba5a75: mounted plate and printer prompts
def test_set_plate_and_answer_flow_use_pygmy_tools():
    c = P.PygmyConn("p1s", None, FakeClient()); cl = c.c
    c.set_plate("Textured PEI Plate")
    tok = c.prepare_answer("0300_4000", 1)
    c.confirm_answer("TOK")
    names = [(t, a.get("plate") or a.get("action") or a.get("token")) for t, a in cl.calls]
    assert names == [("set_plate", "Textured PEI Plate"), ("prepare_answer", 1), ("confirm_answer", "TOK")]
    assert all(a["idempotency_key"].startswith("bmcp-") for t, a in cl.calls if t in ("set_plate", "confirm_answer"))
    assert "idempotency_key" not in cl.calls[1][1] and tok["summary"] is None


def test_plate_refusal_points_to_set_plate():
    class Refuses(FakeClient):
        def call(self, tool, args, timeout=30.0):
            if tool == "prepare_print_start":
                raise PrinterError('pygmy prepare_print_start: {"errore": "needs the Textured PEI Plate plate"}')
            return super().call(tool, args, timeout)
    c = P.PygmyConn("p1s", None, Refuses())
    with pytest.raises(PrinterError, match="set_plate"):
        c.prepare(7, None, "B1")


def test_attention_answers_reach_status_hms():
    st = {**STATUS, "attention": [{"code": "0300_4000", "description": "x", "answers": [{"id": 1, "label": "Ignore"}]}]}
    s = M.summarize("p1s", P.to_raw(st), 1.0)
    assert s["hms"][0]["answers"][0]["label"] == "Ignore"
