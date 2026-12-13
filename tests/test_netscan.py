"""Skenování sítě: rozsah, ARP, výrobci, NetBIOS, průběh skenu a okno."""
import re
import struct
import sys
import time

import pytest

from netmonitor.core import netscan, target_order
from netmonitor.core.config import PingTarget
from netmonitor.core.network_info import InterfaceInfo

from .test_gui_smoke import ctrl, pump, qapp  # noqa: F401


def iface(ip="192.168.14.118", mask="255.255.255.0", **kw):
    return InterfaceInfo(name="eth0", display_name="Ethernet", is_up=True, ipv4=(ip,), ipv4_masks=(mask,), **kw)


# ---------------------------------------------------------------------------- rozsah
def test_default_range_follows_adapter():
    assert netscan.default_range(iface())[0] == "192.168.14.0/24"
    assert netscan.default_range(iface(mask="255.255.254.0"))[0] == "192.168.14.0/23"
    big, note = netscan.default_range(iface("10.20.30.40", "255.255.0.0"))
    assert big == "10.20.30.0/24" and "10.20.0.0/16" in note
    assert netscan.default_range(None)[0] == ""
    assert netscan.default_range(iface("169.254.3.4", "255.255.0.0"))[0] == ""
    assert netscan.default_range(InterfaceInfo(name="x", display_name="x", ipv4=("192.168.1.5",)))[0] == "192.168.1.0/24"


def test_parse_range_formats_and_limits():
    assert len(netscan.parse_range("192.168.14.0/24")) == 254
    assert netscan.parse_range("192.168.14.77/24")[0] == "192.168.14.1"           # adresa uvnitř sítě stačí
    assert netscan.parse_range("192.168.1.10-12") == ["192.168.1.10", "192.168.1.11", "192.168.1.12"]
    assert netscan.parse_range("10.0.0.250-10.0.1.2")[-1] == "10.0.1.2"
    assert netscan.parse_range(" 192.168.1.5 ") == ["192.168.1.5"]
    assert len(netscan.parse_range("10.0.0.0/20")) == 4094
    for bad in ("", "10.0.0.0/16", "300.1.1.1", "192.168.1.50-10", "abc", "224.0.0.1", "10.0.0.0/33"):
        with pytest.raises(ValueError):
            netscan.parse_range(bad)


# ---------------------------------------------------------------------------- ARP a výrobci
LINUX = """IP address       HW type     Flags       HW address            Mask     Device
192.168.14.1     0x1         0x2         24:5a:4c:11:22:33     *        eth0
192.168.14.50    0x1         0x0         00:00:00:00:00:00     *        eth0
192.168.14.60    0x1         0x2         b8:27:eb:aa:bb:cc     *        eth0
"""
WINDOWS = """Rozhraní: 192.168.14.118 --- 0x7
  Internetová adresa    Fyzická adresa        Typ
  192.168.14.1          24-5a-4c-11-22-33     dynamická
  192.168.14.20         00-11-32-0a-0b-0c     dynamická
  192.168.14.255        ff-ff-ff-ff-ff-ff     statická
  224.0.0.22            01-00-5e-00-00-16     statická
"""
MACOS = """? (192.168.14.1) at 24:5a:4c:11:22:33 on en0 ifscope [ethernet]
? (192.168.14.33) at 2:aa:bb:cc:dd:e on en0 ifscope [ethernet]
? (192.168.14.34) at (incomplete) on en0 ifscope [ethernet]
"""


def test_parse_arp_table_all_platforms():
    assert netscan.parse_arp_table(LINUX) == {"192.168.14.1": "24:5A:4C:11:22:33",
                                              "192.168.14.60": "B8:27:EB:AA:BB:CC"}
    assert netscan.parse_arp_table(WINDOWS) == {"192.168.14.1": "24:5A:4C:11:22:33",
                                                "192.168.14.20": "00:11:32:0A:0B:0C"}
    assert netscan.parse_arp_table(MACOS) == {"192.168.14.1": "24:5A:4C:11:22:33",
                                              "192.168.14.33": "02:AA:BB:CC:DD:0E"}


def test_vendor_lookup():
    assert netscan.vendor_for("B8:27:EB:00:00:01").startswith("Raspberry Pi")
    assert netscan.vendor_for("24-5a-4c-00-00-01") == "Ubiquiti"
    assert netscan.vendor_for("00:11:32:00:00:01") == "Synology"
    assert netscan.vendor_for("02:aa:bb:cc:dd:ee") == "náhodná / lokální MAC"
    assert netscan.vendor_for("nesmysl") == ""


# ---------------------------------------------------------------------------- NetBIOS
def nbstat_reply(txid, names):
    head = struct.pack(">HHHHHH", txid, 0x8400, 0, 1, 0, 0)
    qname = b"\x20" + b"CK" + b"AA" * 15 + b"\x00"
    body = bytes([len(names)]) + b"".join(n.ljust(15).encode() + bytes([suffix]) + struct.pack(">H", flags)
                                          for n, suffix, flags in names) + b"\x00" * 46
    return head + qname + struct.pack(">HHIH", 0x21, 1, 0, len(body)) + body


def test_netbios_packet_and_response():
    pkt = netscan.netbios_query_packet(0x1234)
    assert pkt[:2] == b"\x12\x34" and pkt[12:14] == b"\x20C" and pkt[-4:] == b"\x00\x21\x00\x01"
    reply = nbstat_reply(0x1234, [("WORKGROUP", 0x00, 0x8400), ("OBYVAK", 0x00, 0x0400), ("OBYVAK", 0x20, 0x0400)])
    assert netscan.parse_netbios_response(reply, 0x1234) == "OBYVAK"
    assert netscan.parse_netbios_response(reply, 0x9999) == ""
    assert netscan.parse_netbios_response(b"\x12\x34", 0x1234) == ""


# ---------------------------------------------------------------------------- sken
def test_web_url_prefers_https_and_custom_ports():
    assert netscan.Host("10.0.0.1", ports=(80, 443)).web_url() == "https://10.0.0.1"
    assert netscan.Host("10.0.0.1", ports=(22, 8006)).web_url() == "https://10.0.0.1:8006"
    assert netscan.Host("10.0.0.1", ports=(80,)).web_url() == "http://10.0.0.1"
    assert netscan.Host("10.0.0.1", ports=(22,)).web_url() is None


def fake_scan(**kw):
    seen = {}
    replies = {"192.168.14.1": 1.2, "192.168.14.118": 0.1, "192.168.14.60": 4.0}
    stats = netscan.scan(
        netscan.parse_range("192.168.14.0/24"), lambda ip, t: replies.get(ip),
        lambda h: seen.__setitem__(h.ip, h), self_ip="192.168.14.118", self_mac="d8:bb:c1:01:02:03",
        gateway="192.168.14.1",
        arp=lambda: {"192.168.14.1": "24:5A:4C:11:22:33", "192.168.14.60": "B8:27:EB:AA:BB:CC",
                     "192.168.14.20": "00:11:32:0A:0B:0C", "10.9.9.9": "00:11:22:33:44:55"},
        names=lambda ip: {"192.168.14.20": "nas.lan", "192.168.14.118": "UM760Slim"}.get(ip, ""),
        port_check=lambda ip, port: (ip, port) in {("192.168.14.1", 443), ("192.168.14.20", 5001),
                                                    ("192.168.14.20", 22)},
        **{"local_net": "192.168.14.0/24", "arp_probe": None, "neighbors": None, **kw})
    return stats, seen


def test_scan_finds_ping_and_arp_only_devices_with_details():
    stats, seen = fake_scan()
    assert stats.phase == "done" and stats.total == 254 and stats.alive == 4
    assert set(seen) == {"192.168.14.1", "192.168.14.20", "192.168.14.60", "192.168.14.118"}
    gw, nas, me = seen["192.168.14.1"], seen["192.168.14.20"], seen["192.168.14.118"]
    assert gw.is_gateway and gw.vendor == "Ubiquiti" and gw.ports == (443,) and gw.rtt_ms == 1.2
    assert nas.rtt_ms is None and nas.vendor == "Synology" and nas.name == "nas.lan" and nas.ports == (22, 5001)
    assert nas.web_url() == "https://192.168.14.20:5001"
    assert me.is_self and me.mac == "D8:BB:C1:01:02:03" and me.name == "UM760Slim"
    assert "10.9.9.9" not in seen                              # mimo rozsah se nic nebere


def test_scan_without_ports_and_cancel():
    _, seen = fake_scan(ports=False)
    assert all(h.ports == () for h in seen.values()) and seen["192.168.14.20"].name == "nas.lan"
    stats, seen = fake_scan(cancelled=lambda: True)
    assert stats.phase == "cancelled"


def test_append_to_section():
    items = [PingTarget("A", "1.1.1.1", id="a"), PingTarget("DNS", "", kind="section", id="s1"),
             PingTarget("B", "8.8.8.8", id="b"), PingTarget("LAN", "", kind="section", id="s2")]
    new = PingTarget("N", "10.0.0.5", id="n")
    assert [t.id for t in target_order.append_to_section(items, new, "s1")] == ["a", "s1", "b", "n", "s2"]
    assert [t.id for t in target_order.append_to_section(items, new, "s2")] == ["a", "s1", "b", "s2", "n"]
    assert [t.id for t in target_order.append_to_section(items, new, None)] == ["a", "n", "s1", "b", "s2"]
    assert [t.id for t in target_order.append_to_section(items[:1], new, None)] == ["a", "n"]


# ---------------------------------------------------------------------------- okno
def test_dialog_scans_adds_targets_and_exports(ctrl, monkeypatch, qapp):
    from netmonitor.core.network_info import NetworkSnapshot
    from netmonitor.gui.netscan_dialog import NetScanDialog
    me = iface(mac="d8:bb:c1:01:02:03", gateway="192.168.14.1")
    ctrl.network = NetworkSnapshot(active=me, interfaces=(me,))
    monkeypatch.setattr(netscan, "read_arp_table", lambda: {"192.168.14.20": "00:11:32:0A:0B:0C",
                                                            "192.168.14.1": "24:5A:4C:11:22:33"})
    monkeypatch.setattr(netscan, "host_name", lambda ip: "nas.lan" if ip == "192.168.14.20" else "")
    monkeypatch.setattr(netscan, "tcp_open", lambda ip, port: (ip, port) == ("192.168.14.20", 5001))
    scan = netscan.scan
    monkeypatch.setattr(netscan, "scan", lambda *a, **k: scan(*a, **{**k, "arp": netscan.read_arp_table,
                                                                     "names": netscan.host_name,
                                                                     "port_check": netscan.tcp_open,
                                                                     "arp_probe": None, "neighbors": None}))
    cfg = ctrl.cfg.copy()
    cfg.ping.targets.append(PingTarget("LAN", "", kind="section", id="lan"))
    ctrl.update_config(cfg)
    d = NetScanDialog(ctrl)
    d.prepare()
    assert d.range.text() == "192.168.14.0/24" and "Ethernet" in d.note.text()
    assert [d.section.itemText(i) for i in range(d.section.count())] == ["bez sekce", "LAN"]
    d.range.setText("192.168.14.1-30")
    d.start()
    assert d.btn_run.text() == "Zastavit"
    deadline = time.monotonic() + 20
    while d.busy() and time.monotonic() < deadline:
        pump(0.05)
    pump(0.2)
    assert not d.busy() and "Hotovo" in d.status.text()
    rows = {d.table.item(r, 0).data(256 + 1): r for r in range(d.table.rowCount())}
    assert "192.168.14.20" in rows and "192.168.14.1" in rows        # FakePinger odpovídá všem → 30 zařízení
    r = rows["192.168.14.20"]
    assert d.table.item(r, 2).text() == "nas.lan" and d.table.item(r, 4).text() == "Synology"
    assert d.table.item(r, 6).text() == "5001 DSM-S"
    assert "(brána)" in d.table.item(rows["192.168.14.1"], 0).text()
    order = [d.table.item(i, 0).data(256 + 1) for i in range(d.table.rowCount())]
    assert order[:3] == ["192.168.14.1", "192.168.14.2", "192.168.14.3"]     # číselné řazení

    d.table.selectRow(r)
    assert d.btn_web.isEnabled()
    opened = []
    monkeypatch.setattr("netmonitor.gui.netscan_dialog.QDesktopServices.openUrl", lambda url: opened.append(url.toString()))
    d.open_web()
    assert opened == ["https://192.168.14.20:5001"]
    d.section.setCurrentIndex(1)
    d.add_targets()
    added = [t for t in ctrl.cfg.ping.targets if t.host == "192.168.14.20"]
    assert len(added) == 1 and added[0].name == "nas" and added[0].mac == "00:11:32:0A:0B:0C"
    assert ctrl.cfg.ping.targets[-1].host == "192.168.14.20"                 # na konec sekce LAN
    d.add_targets()
    assert "už v seznamu" in d.status.text()
    assert len([t for t in ctrl.cfg.ping.targets if t.host == "192.168.14.20"]) == 1
    d.copy_selected()
    assert qapp.clipboard().text().startswith("192.168.14.20\tnas.lan\t00:11:32:0A:0B:0C\tSynology")
    csv_text = d.csv_text()
    assert csv_text.splitlines()[0] == "IP;Název;MAC;Výrobce;Odezva (ms);Otevřené porty;Změna" and "Synology" in csv_text
    d.range.setText("10.0.0.0/8")
    d.start()
    assert "nejvýš" in d.status.text() and not d.busy()
    d.close()


def test_idn_names_rtt_below_1ms_and_column_widths(ctrl, qapp, monkeypatch):
    from netmonitor.gui.netscan_dialog import NetScanDialog
    from netmonitor.gui.ping_panel import fmt_rtt
    assert netscan.decode_idn("xn--brna-dvr-g6-turret-zrb.lan") == "brána-dvr-g6-turret.lan"
    assert netscan.decode_idn("nas.lan") == "nas.lan" and netscan.decode_idn("xn--zzz-!!.lan") == "xn--zzz-!!.lan"
    monkeypatch.setattr(netscan.socket, "gethostbyaddr", lambda ip: ("xn--brna-dvr-g6-turret-zrb.lan.", [], [ip]))
    assert netscan.reverse_dns("192.168.14.124") == "brána-dvr-g6-turret.lan"
    assert fmt_rtt(0.0) == "<1 ms" and fmt_rtt(0.06) == "0.06 ms" and fmt_rtt(4.7) == "4.7 ms"
    d = NetScanDialog(ctrl)
    d._host(netscan.Host("192.168.14.64", 0.0, "E8:9C:25:DA:A4:11", "ASUSTek COMPUTER", "HerniRyzen", (445,),
                         is_self=True))
    d._host(netscan.Host("192.168.14.65", 1.1, "1C:0B:8B:CA:CD:22", "Ubiquiti"))
    d._done(netscan.ScanStats(total=2, phase="done"))
    assert d.table.item(0, 5).text() == "<1 ms"
    assert "<1;" in d.csv_text().splitlines()[1]
    fm = d.table.fontMetrics()
    for col in (0, 3):
        assert d.table.columnWidth(col) >= fm.horizontalAdvance(d.table.item(0, col).text())
    d.close()



# ---------------------------------------------------------------------------- spolehlivé vyhledávání (1.4.7)
def run(addresses, **kw):
    seen = {}
    stats = netscan.scan(netscan.parse_range(addresses), kw.pop("ping", lambda ip, t: None),
                         lambda h: seen.__setitem__(h.ip, h), names=lambda ip: "", ports=False,
                         **{"arp": lambda: {}, "arp_probe": None, "neighbors": None, **kw})
    return stats, seen


def test_windows_active_arp_ignores_stale_table_entries():
    # .20 blokuje ping, ale odpoví na aktivní ARP; .99 je jen starý záznam v tabulce (zařízení je vypnuté)
    stats, seen = run("192.168.14.1-30", local_net="192.168.14.0/24",
                      ping=lambda ip, t: 1.0 if ip == "192.168.14.1" else None,
                      arp_probe=lambda ip: "00:11:32:0A:0B:0C" if ip == "192.168.14.20" else None,
                      arp=lambda: {"192.168.14.1": "24:5A:4C:11:22:33", "192.168.14.25": "B8:27:EB:00:00:01"})
    assert set(seen) == {"192.168.14.1", "192.168.14.20"}
    assert seen["192.168.14.20"].via == "arp" and seen["192.168.14.20"].vendor == "Synology"
    assert seen["192.168.14.1"].mac == "24:5A:4C:11:22:33" and seen["192.168.14.1"].via == "ping"


def test_linux_waits_for_fresh_neighbor_state():
    tables = iter([
        {"192.168.14.20": ("00:11:32:0A:0B:0C", "DELAY"), "192.168.14.25": ("B8:27:EB:00:00:01", "STALE"),
         "192.168.14.26": ("", "INCOMPLETE")},
        {"192.168.14.20": ("00:11:32:0A:0B:0C", "PROBE"), "192.168.14.25": ("B8:27:EB:00:00:01", "PROBE")},
        {"192.168.14.20": ("00:11:32:0A:0B:0C", "REACHABLE"), "192.168.14.25": ("B8:27:EB:00:00:01", "FAILED")},
    ])
    slept = []
    stats, seen = run("192.168.14.10-30", local_net="192.168.14.0/24", neighbors=lambda: next(tables),
                      sleep=slept.append)
    assert set(seen) == {"192.168.14.20"} and seen["192.168.14.20"].via == "arp"
    assert len(slept) == 2


def test_linux_neighbor_wait_has_a_limit():
    stats, seen = run("192.168.14.20", local_net="192.168.14.0/24",
                      neighbors=lambda: {"192.168.14.20": ("00:11:32:0A:0B:0C", "STALE")},
                      sleep=lambda s: None, neighbor_wait_s=3)
    assert seen == {}                               # starý záznam bez potvrzení se nepočítá


def test_routed_range_uses_tcp_including_refused():
    answers = {("10.20.0.5", 22): "refused", ("10.20.0.6", 443): "open"}
    stats, seen = run("10.20.0.1-40", local_net="192.168.14.0/24",
                      probe=lambda ip, port: answers.get((ip, port)))
    assert set(seen) == {"10.20.0.5", "10.20.0.6"} and all(h.via == "tcp" for h in seen.values())
    assert not stats.errors


def test_firewall_rejecting_everything_is_not_reported_as_devices():
    stats, seen = run("10.20.0.1-40", local_net="192.168.14.0/24",
                      probe=lambda ip, port: "open" if (ip, port) == ("10.20.0.6", 443) else "refused")
    assert set(seen) == {"10.20.0.6"} and "Firewall" in stats.errors[0]


def test_cancel_returns_without_waiting_for_slow_lookups():
    flag = {"stop": False}

    def slow_name(ip):
        flag["stop"] = True
        time.sleep(3)
        return "x"
    t = time.monotonic()
    stats = netscan.scan(["192.168.14.1", "192.168.14.2"], lambda ip, t: 1.0, lambda h: None,
                         cancelled=lambda: flag["stop"], names=slow_name, ports=False, arp=lambda: {},
                         arp_probe=None, neighbors=None)
    assert stats.phase == "cancelled" and time.monotonic() - t < 2.0


def test_parse_neighbors():
    text = """192.168.14.1 dev eth0 lladdr 24:5a:4c:11:22:33 router REACHABLE
192.168.14.20 dev eth0 lladdr 00:11:32:0a:0b:0c STALE
192.168.14.30 dev eth0 FAILED
192.168.14.31 dev eth0 INCOMPLETE
"""
    assert netscan.parse_neighbors(text) == {"192.168.14.1": ("24:5A:4C:11:22:33", "REACHABLE"),
                                             "192.168.14.20": ("00:11:32:0A:0B:0C", "STALE"),
                                             "192.168.14.30": ("", "FAILED"), "192.168.14.31": ("", "INCOMPLETE")}


def test_tcp_probe_open_and_refused():
    import socket as so
    server = so.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    assert netscan.tcp_probe("127.0.0.1", port) == "open"
    server.close()
    t = time.monotonic()
    assert netscan.tcp_probe("127.0.0.1", port) == "refused"
    assert time.monotonic() - t < 1.0              # i na Windows bez opakování SYN


@pytest.mark.skipif(sys.platform != "win32", reason="SendARP je jen ve Windows")
def test_windows_sendarp_signature():
    import socket as so
    with so.socket(so.AF_INET, so.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))
        own = s.getsockname()[0]
    mac = netscan.windows_arp_probe(own)
    assert mac is None or re.fullmatch(r"([0-9A-F]{2}:){5}[0-9A-F]{2}", mac)
    assert netscan.windows_arp_probe("127.0.0.1") is None



# ---------------------------------------------------------------------------- historie (1.4.8)
def H(ip, mac="", name="", **kw):
    return netscan.Host(ip, rtt_ms=1.0, mac=mac, name=name, **kw)


def test_history_first_scan_then_changes(tmp_path):
    from netmonitor.core import netscan_history as nh
    hist = nh.History(tmp_path / "h.json")
    first = [H("10.0.0.1", "AA:00:00:00:00:01"), H("10.0.0.2", "AA:00:00:00:00:02"),
             H("10.0.0.3", "AA:00:00:00:00:03"), H("10.0.0.4", "AA:00:00:00:00:04")]
    c = hist.compare("10.0.0.0/24", first)
    assert c.previous_at == "" and all(ch.status == nh.SAME for ch in c.changes.values())
    hist.save("10.0.0.0/24", first)

    second = [H("10.0.0.1", "AA:00:00:00:00:01"),
              H("10.0.0.22", "AA:00:00:00:00:02"),         # stejné zařízení, jiná IP
              H("10.0.0.3", "BB:00:00:00:00:09"),          # na stejné IP jiné zařízení
              H("10.0.0.9", "CC:00:00:00:00:05")]          # úplně nové
    c = nh.History(tmp_path / "h.json").compare(" 10.0.0.0/24 ", second)   # načte se ze souboru
    st = {ip: ch.status for ip, ch in c.changes.items()}
    assert st == {"10.0.0.1": nh.SAME, "10.0.0.22": nh.IP_CHANGED, "10.0.0.3": nh.MAC_CHANGED,
                  "10.0.0.9": nh.NEW, "10.0.0.4": nh.GONE}
    assert c.changes["10.0.0.22"].detail == "dříve 10.0.0.2"
    assert c.changes["10.0.0.3"].detail == "dříve MAC AA:00:00:00:00:03"
    assert [h.ip for h in c.gone] == ["10.0.0.4"] and c.gone[0].via == "history"
    assert c.count(nh.GONE) == 1 and c.previous_at


def test_history_remembers_devices_seen_earlier_and_is_per_range(tmp_path):
    from netmonitor.core import netscan_history as nh
    hist = nh.History(tmp_path / "h.json")
    hist.save("10.0.0.0/24", [H("10.0.0.5", "AA:00:00:00:00:05")])
    hist.save("10.0.0.0/24", [H("10.0.0.6", "AA:00:00:00:00:06")])          # .5 tehdy chyběl
    c = hist.compare("10.0.0.0/24", [H("10.0.0.5", "AA:00:00:00:00:05"), H("10.0.0.6", "AA:00:00:00:00:06")])
    assert c.changes["10.0.0.5"].status == nh.SAME                           # vrátil se, není „nové“
    other = hist.compare("10.9.0.0/24", [H("10.9.0.1", "AA:00:00:00:00:05")])
    assert other.previous_at == ""
    # bez MAC (za routerem) se zařízení pozná podle IP
    hist.save("10.9.0.0/24", [H("10.9.0.1"), H("10.9.0.2")])
    c = hist.compare("10.9.0.0/24", [H("10.9.0.1"), H("10.9.0.3")])
    assert {ip: ch.status for ip, ch in c.changes.items()} == {"10.9.0.1": nh.SAME, "10.9.0.3": nh.NEW,
                                                               "10.9.0.2": nh.GONE}
    hist.forget("10.9.0.0/24")
    assert hist.compare("10.9.0.0/24", [H("10.9.0.1")]).previous_at == ""


def test_history_survives_corrupt_file(tmp_path):
    from netmonitor.core import netscan_history as nh
    (tmp_path / "h.json").write_text("{nesmysl", encoding="utf-8")
    hist = nh.History(tmp_path / "h.json")
    assert hist.compare("10.0.0.0/24", [H("10.0.0.1")]).previous_at == ""
    hist.save("10.0.0.0/24", [H("10.0.0.1")])
    assert nh.History(tmp_path / "h.json").last("10.0.0.0/24")["hosts"][0]["ip"] == "10.0.0.1"


def test_dialog_shows_new_gone_and_changed(ctrl, qapp, tmp_path):
    from netmonitor.core import netscan_history as nh
    from netmonitor.gui.netscan_dialog import C_CHANGE, NetScanDialog
    d = NetScanDialog(ctrl)
    d.history = nh.History(tmp_path / "h.json")
    d.history.save("192.168.14.0/24", [H("192.168.14.10", "00:11:32:0A:0B:0C", "nas"),
                                       H("192.168.14.20", "B8:27:EB:00:00:01", "pi")])
    d._scan_range = "192.168.14.0/24"
    d._host(H("192.168.14.11", "00:11:32:0A:0B:0C", "nas"))
    d._host(H("192.168.14.30", "DC:A6:32:00:00:02", "novy"))
    d._done(netscan.ScanStats(total=254, phase="done"))
    rows = {d.table.item(r, 0).data(256 + 1): r for r in range(d.table.rowCount())}
    assert d.table.item(rows["192.168.14.11"], C_CHANGE).text() == "změna IP (dříve 192.168.14.10)"
    assert d.table.item(rows["192.168.14.30"], C_CHANGE).text() == "● nové"
    gone = rows["192.168.14.20"]
    assert d.table.item(gone, C_CHANGE).text().startswith("zmizelo (naposledy")
    assert "1 nová, 1 zmizelá, 1 se změnou IP" in d.status.text()
    assert not d.table.isRowHidden(gone)
    d.show_gone.setChecked(False)
    assert d.table.isRowHidden(gone)
    csv_lines = d.csv_text().splitlines()
    assert csv_lines[0].endswith(";Změna") and any(l.endswith(";nové") for l in csv_lines)
    # uložený je jen skutečný výsledek (bez zmizelých) → další stejný sken: .20 už není „zmizelé“ znovu
    assert {h["ip"] for h in d.history.last("192.168.14.0/24")["hosts"]} == {"192.168.14.11", "192.168.14.30"}
    d.forget_history()
    assert d.history.last("192.168.14.0/24") is None
    d.close()
