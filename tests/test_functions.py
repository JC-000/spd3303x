"""OCP, timer, front panel and LAN settings against the simulated supply,
which models the behaviour verified on hardware (see docs/protocol-notes.md)."""

import contextlib
import socket
import threading

import pytest

from siglent_spd3303x.supply import LimitError, SupplyError
from siglent_spd3303x.transport import NoReply, TcpTransport

from test_ramp import clock  # noqa: F401 (fixture)
from test_supply import FakeSupply, psu


@pytest.fixture
def fake():
    return FakeSupply()


# ---- over-current protection ------------------------------------------------

def test_ocp_set_and_read_back(fake):
    p = psu(fake)
    assert p.set_ocp(1, 0.25) == 0.25 and fake.ocp[1] == 0.25
    assert p.set_ocp(2, 3.5) == 3.5  # off


@pytest.mark.parametrize("bad", [-1, 0, 3.6, float("nan"), True])
def test_ocp_out_of_range_never_sent(fake, bad):
    # the supply would turn -1 into 1 A
    with pytest.raises(SupplyError):
        psu(fake).set_ocp(1, bad)
    assert not any("OCP " in c for c in fake.sent)


# ---- timer --------------------------------------------------------------------

def test_timer_step_stored_and_spurious_error_drained(fake):
    p = psu(fake)
    fake.errors.append("-113,Undefined header,OTHER")
    step = p.set_timer_step(1, 2, 5, 0.1, 3)
    assert (step["volts"], step["amps"], step["seconds"]) == (5.0, 0.1, 3)
    assert step["earlier_errors"] == ["-113,Undefined header,OTHER"] and "errors" not in step
    assert fake.errors == []  # the -103 that every TIME:SET logs is gone


def test_timer_step_above_cap_offers_raise(fake):
    with pytest.raises(LimitError) as e:
        psu(fake, ch1_volts=5, ch1_amps=0.5).set_timer_step(1, 1, 12, 1, 3)
    assert e.value.raises == {"ch1_volts": 12.0, "ch1_amps": 1.0}
    assert not any(c.startswith("TIME:SET ") for c in fake.sent)


@pytest.mark.parametrize("secs", [2.7, -1, 10001, True])
def test_timer_step_seconds_must_be_whole_and_in_range(fake, secs):
    with pytest.raises(SupplyError, match="seconds"):
        psu(fake).set_timer_step(1, 1, 1, 0.1, secs)


def test_timer_start_checks_every_step(fake):
    fake.steps[1][0] = [3.0, 0.1, 3]
    fake.steps[1][3] = [20.0, 0.1, 0]  # a 0 s step is checked too
    with pytest.raises(LimitError) as e:
        psu(fake, ch1_volts=5).timer(1, True)
    assert e.value.raises == {"ch1_volts": 20.0}
    assert "TIME CH1,ON" not in fake.sent and not fake.out[1]


def test_timer_start_and_stop(fake):
    fake.steps[1][0] = [3.0, 0.1, 3]
    p = psu(fake, ch1_volts=5)
    r = p.timer(1, True)
    assert r["timer"] and r["output"] and fake.timer[1] and fake.out[1]
    r = p.timer(1, False)
    assert not fake.timer[1] and not fake.out[1]


def test_timer_refused_when_empty_or_coupled(fake):
    with pytest.raises(SupplyError, match="empty"):
        psu(fake).timer(1, True)
    fake.steps[1][0] = [3.0, 0.1, 3]
    fake.track = 1
    with pytest.raises(SupplyError, match="independent"):
        psu(fake).timer(1, True)


def test_switch_on_with_paused_timer_checks_its_steps(fake):
    fake.steps[1][0] = [3.0, 0.1, 3]
    fake.steps[1][1] = [9.0, 0.1, 3]
    fake.timer[1] = True  # paused: timer bit on, output off
    with pytest.raises(LimitError) as e:
        psu(fake, ch1_volts=5).output(1, True)
    assert e.value.raises == {"ch1_volts": 9.0} and not fake.out[1]
    r = psu(fake, ch1_volts=12).output(1, True)
    assert "resumed" in r["note"]


def test_all_off_stops_a_timer_so_it_cannot_resume(fake):
    fake.steps[2][0] = [3.0, 0.1, 3]
    p = psu(fake)
    p.timer(2, True)
    p.all_off()
    assert "TIME CH2,OFF" in fake.sent and not fake.timer[2] and not fake.out[2]


def test_status_shows_timer_ocp_and_selection(fake):
    fake.timer[1] = True  # paused
    fake.ocp[2] = 0.1
    snap = psu(fake).snapshot()
    assert snap["selected"] == 1
    assert snap["channels"]["CH1"]["timer"] == "paused" and "timer_note" in snap["channels"]["CH1"]
    assert snap["channels"]["CH2"]["ocp_amps"] == 0.1 and snap["channels"]["CH2"]["timer"] == "off"


# ---- front panel ----------------------------------------------------------------

def test_waveform_display_and_select(fake):
    p = psu(fake)
    assert p.waveform_display(2, True).ch2.waveform_display
    p.waveform_display(2, True)  # no resend: the supply would log -108
    assert fake.sent.count("OUTP:WAVE CH2,ON") == 1 and fake.errors == []
    assert p.select(2) == 2 and fake.inst == 2


# ---- LAN settings -----------------------------------------------------------------

def test_lan_change_refused_over_lan(fake):
    fake.name = "tcp:169.254.100.10:5025"
    with pytest.raises(SupplyError, match="over USB"):
        psu(fake).set_lan(dhcp=True)


def test_lan_static_needs_dhcp_off(fake, clock):  # noqa: F811
    fake.lan["DHCP"] = True
    with pytest.raises(SupplyError, match="DHCP off"):
        psu(fake).set_lan(ip="192.168.1.50")
    now = psu(fake).set_lan(dhcp=False, ip="192.168.1.50", mask="255.255.255.0", gateway="192.168.1.1")
    assert now["ip"] == "192.168.1.50" and now["dhcp"] is False
    assert psu(fake).set_lan(dhcp=True)["dhcp"] is True


@pytest.mark.parametrize("kw", [{"ip": "300.1.1.1"}, {"mask": "255.0.255.0"}, {"gateway": "router"}])
def test_lan_bad_addresses_refused(fake, kw):
    with pytest.raises(SupplyError):
        psu(fake).set_lan(dhcp=False, **kw)
    assert not any(c.split()[0] in ("IP", "MASK", "GATE", "DHCP") for c in fake.sent)


# ---- TCP: a late reply must not be taken for the next one ---------------------------

def test_tcp_late_reply_is_not_read_as_the_next_answer():
    srv = socket.create_server(("127.0.0.1", 0))
    missed, sent_late = threading.Event(), threading.Event()

    def serve(conn):
        with conn, contextlib.suppress(OSError), conn.makefile("rb") as lines:  # the client may reset
            for line in lines:
                if line == b"SLOW?\n":
                    missed.wait(10)  # only once the client has given up
                    try:
                        conn.sendall(b"late\n")
                    except OSError:
                        pass
                    sent_late.set()
                elif line == b"*IDN?\n":
                    conn.sendall(b"idn\n")
                elif line == b"*OPC?\n":
                    conn.sendall(b"1\n")

    def run():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=serve, args=(conn,), daemon=True).start()

    threading.Thread(target=run, daemon=True).start()
    # a generous timeout for everything that is answered: only SLOW? may run out
    t = TcpTransport("127.0.0.1", srv.getsockname()[1], timeout=5, lock_timeout=1)
    try:
        with pytest.raises(NoReply):
            t.query("SLOW?", timeout=0.2)
        missed.set()
        assert sent_late.wait(5)  # the late reply is on its way on the old connection
        assert t.query("*IDN?") == "idn"
    finally:
        missed.set()
        t.close()
        srv.close()


def test_tcp_connects_only_when_something_is_sent():
    # closing a connection that sent nothing makes the real supply reset the next one
    srv = socket.create_server(("127.0.0.1", 0))
    srv.settimeout(0.3)
    t = TcpTransport("127.0.0.1", srv.getsockname()[1], timeout=0.2, lock_timeout=1)
    t.close()
    with pytest.raises(TimeoutError):
        srv.accept()
    srv.close()


def test_switch_on_that_trips_ocp_says_so(fake):
    fake.trip_on_switch_on = True
    fake.ocp[1] = 0.001
    with pytest.raises(SupplyError, match="over-current protection cut it off at 0.001 A"):
        psu(fake).output(1, True)
    assert "ocp_message" in psu(fake).snapshot()
    fake.ocp_message = False  # an arrow key pressed
    assert "ocp_message" not in psu(fake).snapshot()


# ---- expected setpoints at switch-on ---------------------------------------------

def test_switch_on_refused_when_setpoints_are_not_the_expected_ones(fake):
    p = psu(fake)
    p.set_channel(1, 5.0, 0.2)
    fake.sp[1][0] = 4.2  # someone turns the knob
    with pytest.raises(SupplyError, match="voltage is 4.200 V, not the expected 5.000 V"):
        p.output(1, True, expect_volts=5.0, expect_amps=0.2)
    assert not fake.out[1] and "OUTP CH1,ON" not in fake.sent


def test_switch_on_with_expected_setpoints_reports_them(fake):
    p = psu(fake)
    p.set_channel(1, 5.0, 0.2)
    r = p.output(1, True, expect_volts=5, expect_amps=0.2)
    assert r["output"] and (r["set_volts"], r["set_amps"]) == (5.0, 0.2)


def test_expected_setpoints_rechecked_after_switch_on(fake, monkeypatch):
    p = psu(fake)
    p.set_channel(1, 5.0, 0.2)
    real = p._await_output

    def knob_turned_meanwhile(chans, on):
        st = real(chans, on)
        fake.sp[1][1] = 0.9
        return st

    monkeypatch.setattr(p, "_await_output", knob_turned_meanwhile)
    with pytest.raises(SupplyError, match="current limit is 0.900 A"):
        p.output(1, True, expect_volts=5, expect_amps=0.2)
    assert not fake.out[1]  # switched off again


def test_ch3_cannot_take_expected_values(fake):
    with pytest.raises(SupplyError, match="CH3"):
        psu(fake).output(3, True, expect_volts=5)


# ---- regressions from the adversarial review ------------------------------------------

def test_switch_on_whose_confirmation_fails_is_switched_off(fake):
    p = psu(fake)
    real_write = fake.write

    def write(line):
        real_write(line)
        if line == "*OPC?" and fake.sent[-2] == "OUTP CH1,ON":
            fake._reply = None  # processed, but the confirmation is lost
    fake.write = write
    with pytest.raises(SupplyError, match=r"has been switched off \(confirmed\)"):
        p.output(1, True)
    assert not fake.out[1] and fake.sent.count("OUTP CH1,OFF") >= 1


def test_timer_start_whose_confirmation_fails_is_stopped(fake):
    fake.steps[1][0] = [3.0, 0.1, 3]
    p = psu(fake)
    real_write = fake.write

    def write(line):
        real_write(line)
        if line == "*OPC?" and fake.sent[-2] == "TIME CH1,ON":
            fake._reply = None
    fake.write = write
    with pytest.raises(SupplyError, match="switched off"):
        p.timer(1, True)
    assert not fake.timer[1] and not fake.out[1]


def test_tracking_change_refused_while_a_timer_is_paused(fake):
    fake.timer[1] = True
    with pytest.raises(SupplyError, match="timer"):
        psu(fake).set_tracking("series")
    assert not any(c.startswith("OUTP:TRACK") for c in fake.sent)


def test_paused_timer_steps_checked_at_switch_on_in_series_mode(fake):
    fake.track, fake.timer[1] = 1, True  # set from the front panel
    fake.steps[1][1] = [9.0, 0.1, 3]
    with pytest.raises(LimitError):
        psu(fake, ch1_volts=5).output(1, True)
    assert not fake.out[1]


def test_all_off_reconnects_after_the_supply_resets_the_connection():
    import struct
    got: list[bytes] = []
    srv = socket.create_server(("127.0.0.1", 0))
    srv.settimeout(5)

    def run():
        reset_done = False
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            buf = b""
            with conn:
                while chunk := conn.recv(4096):
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        got.append(line)
                        if line == b"OUTP CH1,OFF" and not reset_done:
                            reset_done = True
                            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                            break  # closing now sends a reset
                        if line == b"*OPC?":
                            conn.sendall(b"1\n")
                        elif line == b"SYST:STAT?":
                            conn.sendall(b"0x4\n")
                    else:
                        continue
                    break

    threading.Thread(target=run, daemon=True).start()
    from siglent_spd3303x.supply import SPD3303X, Limits
    t = TcpTransport("127.0.0.1", srv.getsockname()[1], timeout=1, lock_timeout=1)
    p = SPD3303X(t, Limits(), settle_s=0, confirm_s=0.2)
    try:
        p.all_off()
    finally:
        t.close()
        srv.close()
    for cmd in (b"OUTP CH1,OFF", b"OUTP CH2,OFF", b"OUTP CH3,OFF"):
        assert cmd in got
    assert got.count(b"OUTP CH1,OFF") == 2  # resent on a fresh connection
