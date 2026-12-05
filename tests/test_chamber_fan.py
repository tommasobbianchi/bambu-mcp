import importlib.util
from pathlib import Path
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location(
    "chamber_fan_off", Path(__file__).resolve().parent.parent / "scripts" / "chamber_fan_off.py")
cf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cf)


class FakeConn:
    def __init__(self):
        self.state_v, self.fan = "IDLE", 0

    def ensure(self):
        pass

    def state(self):
        return {"print": {"gcode_state": self.state_v, "_pygmy_fans": {"part": 0, "aux": 0, "chamber": self.fan}}}


class FakeSvc:
    def __init__(self, obey=True):
        self.c = {"p1s": FakeConn(), "a1mini": FakeConn()}
        self.printers = {"p1s": SimpleNamespace(serial="01P00C4C1300919"),
                         "a1mini": SimpleNamespace(serial="0309DA000000000")}
        self.sent, self.obey = [], obey

    def conn(self, n):
        return self.c[n]

    def command(self, n, payload, dry):
        if dry:
            return {"dry_run": True, "sent": False}
        self.sent.append((n, payload["print"]["param"].strip()))
        if self.obey:
            self.c[n].fan = 0
        return {"dry_run": False, "sent": True}


def test_defaults_skip_printers_without_chamber_fan():
    assert cf.default_printers(FakeSvc()) == ["p1s"]


def test_chamber_pct_from_both_sources():
    assert cf.chamber_pct({"_pygmy_fans": {"chamber": 67}}) == 67
    assert cf.chamber_pct({"big_fan2_speed": "15"}) == 100 and cf.chamber_pct({}) is None


def test_fan_off_after_print_end_and_verified():
    s = FakeSvc(); g = cf.FanGuard(s, ["p1s"])
    s.c["p1s"].state_v, s.c["p1s"].fan = "RUNNING", 67
    g.step("p1s", 0)
    s.c["p1s"].state_v = "FINISH"          # print ends, firmware leaves the fan on
    g.step("p1s", 5)
    assert s.sent == [("p1s", "M106 P3 S0")] and s.c["p1s"].fan == 0
    g.step("p1s", 12)
    assert not g.pending and len(s.sent) == 1


def test_never_acts_while_printing_and_cancels_during_delay():
    s = FakeSvc(); g = cf.FanGuard(s, ["p1s"], delay=60)
    s.c["p1s"].state_v, s.c["p1s"].fan = "RUNNING", 67
    g.step("p1s", 0)
    s.c["p1s"].state_v = "FINISH"; g.step("p1s", 5)
    assert g.pending and not s.sent
    s.c["p1s"].state_v = "RUNNING"; g.step("p1s", 30)   # a new print starts inside the delay
    assert not g.pending and not s.sent


def test_catch_up_when_started_after_the_end_and_retry_limit():
    s = FakeSvc(obey=False); g = cf.FanGuard(s, ["p1s"], retries=2, verify_s=6)
    s.c["p1s"].state_v, s.c["p1s"].fan = "FINISH", 40
    for t in (0, 6, 12, 18):
        g.step("p1s", t)
    assert len(s.sent) == 2 and not g.pending          # gave up after 2 tries, no endless fight


def test_dry_run_and_fan_already_off_send_nothing():
    s = FakeSvc(); g = cf.FanGuard(s, ["p1s"], dry_run=True)
    s.c["p1s"].state_v, s.c["p1s"].fan = "FINISH", 40
    g.step("p1s", 0)
    assert not s.sent
    s2 = FakeSvc(); g2 = cf.FanGuard(s2, ["p1s"])
    s2.c["p1s"].state_v, s2.c["p1s"].fan = "FINISH", 0
    g2.step("p1s", 0)
    assert not s2.sent
