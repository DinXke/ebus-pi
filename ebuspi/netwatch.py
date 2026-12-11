"""Wifi met terugval-hotspot (zelfde aanpak als het KHZS-timingkastje).

Elke 5 s: is er netwerk (ethernet of wifi-client)? Zo niet, na `after_s` de hotspot starten met een
captive portal (dnsmasq van NetworkManager stuurt elke naam naar het beheer). Komt het netwerk terug en
gebruikt niemand de hotspot, dan gaat hij weer uit. Zonder gebruikers wordt af en toe opnieuw geprobeerd
met de bewaarde wifi-netwerken (de Pi 3 heeft maar één radio: hotspot en client gaan niet samen).

Watchdog: na een stroomonderbreking start de Pi soms sneller dan de firewall (DHCP-server). Dan hangt hij aan
het netwerk zonder bruikbaar IPv4-adres (geen of 169.254.x) of, met een netwerkkabel, staat de verbinding stil.
Zo'n toestand `no_ip_s` lang = de verbinding opnieuw opzetten (nieuwe DHCP-aanvraag). Ook als de tunnel naar
Flux `no_contact_s` lang niets hoorde terwijl er wel een adres is. Daarna wachten met verdubbelen (5 min tot
`kick_max_s`); zodra alles in orde is, begint het opnieuw van voren.
"""
import logging
import threading
import time

log = logging.getLogger("ebuspi.net")
KICK_FIRST_S = 300


class NetWatch:
    def __init__(self, cfg, wifi, system, clock=time.time, contact=None):
        self.cfg = cfg                  # dict 'network'
        self.wifi, self.system = wifi, system
        self.clock = clock
        self.contact = contact          # () -> laatste contact met Flux (tunnel), of None als de tunnel uit staat
        self.started = clock()
        self.no_ip_since = None
        self.next_kick = 0.0
        self.kick_wait = KICK_FIRST_S
        self.kicks = 0
        self.last_kick = None
        self.since_uplink = clock()
        self.ap_on = False
        self.ap_reason = ""
        self.last_retry = 0.0
        self.busy = threading.Event()   # het beheer is aan het verbinden: niets forceren
        self.uplinks = []

    def start_ap(self, reason):
        c = self.cfg
        self.system.captive(True, c["hotspot_ip"])
        if self.wifi.start_ap(c["hotspot_ssid"], c.get("hotspot_password", ""), c["hotspot_ip"]):
            self.ap_on, self.ap_reason = True, reason
            log.info("hotspot %s actief (%s)", c["hotspot_ssid"], reason)
            return True
        self.system.captive(False)
        return False

    def stop_ap(self):
        self.wifi.stop_ap()
        self.system.captive(False)
        self.ap_on, self.ap_reason = False, ""
        log.info("hotspot uit")

    def step(self):
        now = self.clock()
        self.uplinks = self.wifi.uplink()
        up = bool(self.uplinks)
        if up:
            self.since_uplink = now
        self.ap_on = self.wifi.ap_active()
        if self.busy.is_set():
            return
        self.watchdog(now, up)
        if not up and not self.ap_on and now - self.since_uplink >= float(self.cfg.get("after_s", 60)):
            self.start_ap("geen netwerk")
        elif self.ap_on and up and self.wifi.ap_clients() == 0:
            self.stop_ap()
        elif self.ap_on and not up and self.wifi.saved() and self.wifi.ap_clients() == 0 \
                and now - self.last_retry >= float(self.cfg.get("retry_s", 180)):
            self.last_retry = now
            log.info("hotspot zonder gebruikers: bewaarde wifi opnieuw proberen")
            self.stop_ap()
            self.wifi.reconnect()
            t0 = self.clock()
            while self.clock() - t0 < 40 and not self.wifi.uplink():
                time.sleep(3)
            if self.wifi.uplink():
                self.since_uplink = self.clock()
            else:
                self.start_ap("geen netwerk")

    def watchdog(self, now, up):
        c = self.cfg
        if not c.get("watchdog", True) or self.ap_on:
            return
        no_ip_s, no_contact_s = float(c.get("no_ip_s", 120)), float(c.get("no_contact_s", 900))
        reason, targets = None, []
        good = [d for d in self.uplinks
                if any(not ip.startswith("169.254.") for ip in self.wifi.ipv4(d["device"]))]
        stuck = []
        if not up and hasattr(self.wifi, "devices"):
            # kabel steekt erin, maar NetworkManager verbindt niet (meer)
            stuck = [d for d in self.wifi.devices() if d["type"] == "ethernet" and d["state"] == "disconnected"]
        if (self.uplinks and not good) or stuck:
            self.no_ip_since = self.no_ip_since or now
            if now - self.no_ip_since >= no_ip_s:
                reason, targets = "geen IP-adres (DHCP)", self.uplinks or stuck
        else:
            self.no_ip_since = None
            last = self.contact() if (good and self.contact) else None
            if last is not None and now - max(last, self.started) >= no_contact_s:
                reason, targets = "geen contact met Flux", good
        if reason is None:
            self.kick_wait, self.next_kick = KICK_FIRST_S, 0.0
            return
        if now < self.next_kick:
            return
        ok = [self.wifi.kick(d["device"], d.get("connection", "")) for d in targets]
        self.kicks += 1
        self.last_kick = {"at": now, "reason": reason, "devices": [d["device"] for d in targets], "ok": all(ok)}
        log.warning("watchdog: %s -> verbinding opnieuw opgezet (%s, %s)", reason,
                    ", ".join(d["device"] for d in targets), "gelukt" if all(ok) else "mislukt")
        self.next_kick = now + self.kick_wait
        self.kick_wait = min(self.kick_wait * 2, float(c.get("kick_max_s", 3600)))

    def status(self):
        return {"uplink": self.uplinks, "hotspot": self.ap_on, "hotspot_reason": self.ap_reason,
                "hotspot_ssid": self.cfg.get("hotspot_ssid"), "offline_s": round(self.clock() - self.since_uplink),
                "watchdog": {"kicks": self.kicks, "last": self.last_kick,
                             "no_ip_s": round(self.clock() - self.no_ip_since) if self.no_ip_since else None}}

    def run(self, stop):
        while not stop.is_set():
            if self.cfg.get("enabled", True):
                try:
                    self.step()
                except Exception as e:      # noqa: BLE001 - de bewaking mag nooit stoppen
                    log.warning("netwatch: %s", e)
            stop.wait(5)
