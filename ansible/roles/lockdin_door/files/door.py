#!/usr/bin/env python3
"""
LockdIn doer-klient (Raspberry Pi 5).

Tynd klient: laeser RFID-kort, tager et billede (eller beder om PIN) og
spoerger adgangs-servicen paa VM'en over MQTT/TLS. Doeren traeffer ALDRIG
selv en beslutning - den aabner kun paa et svar eller en kommando fra
serveren. Ingen svar = ingen adgang (fail closed).

En Pi kan betjene flere doere ("doors" i config). I PoC'en har Pi'en een
RFID-laeser, et numpad og et kamera, og hver doer illustreres af en LED:
  A + kort  -> hoveddoeren
  B + kort  -> oekonomi
  kort alene -> den foerste doer i listen
Hver doer har sin egen MQTT-forbindelse (eget device_id, status og LWT),
saa serveren ser dem som to selvstaendige doere.

MQTT-emner (skal matche services/access_service/access_service.py):
  <prefix>/<device_id>/request   Pi -> service   {"request_id","card_uid","method",...}
  <prefix>/<device_id>/response  service -> Pi   {"request_id","granted","reason","user","open_seconds"}
  <prefix>/<device_id>/status    Pi -> service   {"online": bool} (retained + LWT)
  <prefix>/<device_id>/command   service -> Pi   {"action":"open", "open_seconds": 5}

LED'er: med "led_green_pin"/"led_red_pin" i hardware er der to faelles
status-LED'er for alle doere: GROEN lyser = doeren er aaben, ROED lyser =
adgang naegtet. Hvilken doer staar paa OLED'en. Uden dem har hver doer sin
egen LED/relae (led_pin): konstant = aaben, 3 hurtige blink = afvist.

Brug:
  door.py --config /etc/lockdin/door.json           normal drift (systemd)
  door.py --config /etc/lockdin/door.json --check   test TLS/login og afslut
  door.py --config /etc/lockdin/door.json --read-card   vis kort-UID'er (til registrering)
Med "simulate": true i config laeses kort/PIN/A/B fra tastaturet og billedet
fra en fil, saa scriptet kan testes paa en laptop uden hardware.
"""

import argparse
import base64
import io
import json
import logging
import queue
import signal
import ssl
import sys
import threading
import time
import uuid

log = logging.getLogger("lockdin-door")

MAX_IMAGE_BYTES = 512 * 1024   # access_service afviser stoerre billeder


# ---------------------------------------------------------------------------
# Hardware - hver del kan erstattes af en simuleret udgave
# ---------------------------------------------------------------------------

class Relay:
    """Laasen - i PoC'en en LED. Standardtilstand = laast (slukket)."""

    def __init__(self, pin, active_high=True):
        from gpiozero import OutputDevice
        self._dev = OutputDevice(pin, active_high=active_high, initial_value=False)
        self._timer = None
        self._lock = threading.Lock()

    def open_for(self, seconds):
        with self._lock:
            if self._timer:
                self._timer.cancel()
            self._dev.on()
            self._timer = threading.Timer(seconds, self._dev.off)
            self._timer.daemon = True
            self._timer.start()

    def blink(self, times, on=0.15, off=0.15):
        """Signal uden at aabne (valgt/afvist). Blokerer ikke."""
        def run():
            for _ in range(times):
                with self._lock:
                    if self._timer and self._timer.is_alive():
                        return            # doeren er aaben - forstyr ikke
                    self._dev.on()
                time.sleep(on)
                self._dev.off()
                time.sleep(off)
        threading.Thread(target=run, daemon=True).start()

    def close(self):
        with self._lock:
            if self._timer:
                self._timer.cancel()
            self._dev.off()


class RfidReader:
    """MFRC522 over SPI. Returnerer UID som '04:A3:2F:1B' (som i users-tabellen)."""

    def __init__(self, hw):
        from mfrc522 import MFRC522   # bruger RPi.GPIO -> python3-rpi-lgpio paa Pi 5
        self._r = MFRC522(pin_rst=hw["rfid_rst_pin_board"])
        version = self._r.Read_MFRC522(0x37)
        # Aegte NXP = 0x91/0x92, kloner fx 0x18/0x88/0xB2. 0x00/0xFF = MISO
        # flyder, dvs. chippen svarer ikke (typisk en loes MISO-ledning).
        if version in (0x00, 0xFF):
            log.warning("RC522 svarer ikke (VersionReg=0x%02X) - tjek MISO/SDA-ledninger", version)
        else:
            log.info("RC522 fundet (VersionReg=0x%02X)", version)

    def read_uid(self):
        """Ikke-blokerende. None hvis intet kort."""
        status, _ = self._r.MFRC522_Request(self._r.PICC_REQIDL)
        if status != self._r.MI_OK:
            return None
        status, uid = self._r.MFRC522_Anticoll()
        if status != self._r.MI_OK or len(uid) < 5:
            return None
        # De 4 foerste bytes er UID'et, den 5. er en checksum (BCC)
        return ":".join(f"{b:02X}" for b in uid[:4])


class Keypad:
    """4x4 matrix-tastatur. Raekker = udgange, kolonner = indgange med pull-up."""

    def __init__(self, hw):
        from gpiozero import DigitalInputDevice, DigitalOutputDevice
        self._rows = [DigitalOutputDevice(p, initial_value=True) for p in hw["keypad_rows"]]
        self._cols = [DigitalInputDevice(p, pull_up=True) for p in hw["keypad_cols"]]
        self._keys = hw["keypad_keys"]
        self._last = None

    def _scan(self):
        for r, row in enumerate(self._rows):
            row.off()                     # traek raekken lav
            time.sleep(0.001)
            for c, col in enumerate(self._cols):
                if col.is_active:         # pull-up: aktiv = lav = tast trykket
                    row.on()
                    return self._keys[r][c]
            row.on()
        return None

    def poll_key(self):
        """Ikke-blokerende. Returnerer en tast een gang pr. tryk, ellers None."""
        key = self._scan()
        new = key if key and key != self._last else None
        self._last = key
        return new

    def read_pin(self, timeout, on_change=None):
        """Tast cifre, afslut med '#'. '*' sletter. None ved timeout.
        on_change(antal_cifre) kaldes ved hver aendring (til skaermen)."""
        digits, deadline = "", time.monotonic() + timeout
        while time.monotonic() < deadline:
            key = self.poll_key()
            if key == "#":
                return digits
            if key == "*":
                digits = ""
            elif key and key.isdigit() and len(digits) < 12:
                digits += key
            else:
                key = None
            if key and on_change:
                on_change(len(digits))
            time.sleep(0.03)
        return None


class Camera:
    def __init__(self, hw):
        from picamera2 import Picamera2
        self._cam = Picamera2()
        self._cam.configure(self._cam.create_still_configuration(
            main={"size": (hw["camera_width"], hw["camera_height"])}))
        self._cam.options["quality"] = hw["jpeg_quality"]
        self._cam.start()
        self._lock = threading.Lock()
        time.sleep(1)   # lad auto-eksponering falde paa plads

    def capture_jpeg(self):
        with self._lock:
            buf = io.BytesIO()
            self._cam.capture_file(buf, format="jpeg")
            return buf.getvalue()


REASON_TEXT = {
    "unknown_card": "Ukendt kort",
    "inactive": "Konto inaktiv",
    "expired": "Adgang udløbet",
    "locked": "Konto låst",
    "face_opt_out": "Brug PIN",
    "no_face_enrolled": "Intet ansigt gemt",
    "no_face_detected": "Intet ansigt set",
    "bad_image": "Billedfejl",
    "face_mismatch": "Ansigt ikke genkendt",
    "no_pin": "Ingen PIN oprettet",
    "wrong_pin": "Forkert PIN",
    "no_permission": "Ingen adgang",
    "bad_request": "Ugyldig anmodning",
    "unknown_door": "Ukendt dør",
    "timeout": "Intet svar fra server",
    "offline": "Ingen forbindelse",
    "no_pin_entered": "Ingen PIN tastet",
}


class Display:
    """OLED (SSD1306/SH1106, 128x64, I2C). Fejler skaermen, koerer doeren videre uden."""

    def __init__(self, hw):
        cfg = hw.get("display") or {}
        self._dev = None
        self._lock = threading.Lock()
        self._timer = None
        self.idle_lines = lambda: ("LockdIn", "Tryk A/B", "og scan kort")
        self._last_idle = None
        self._showing_idle = False
        if not cfg.get("enabled"):
            return
        try:
            from luma.core.interface.serial import i2c
            from luma.oled.device import sh1106, ssd1306
            from PIL import ImageFont
            driver = {"ssd1306": ssd1306, "sh1106": sh1106}[cfg.get("driver", "ssd1306")]
            serial = i2c(port=int(cfg.get("i2c_port", 1)), address=int(cfg.get("address", 0x3C)))
            self._dev = driver(serial, rotate=int(cfg.get("rotate", 0)))
            font = "/usr/share/fonts/truetype/dejavu/DejaVuSans"
            try:
                # Overskriften faar den stoerste skrift, der kan vaere paa een linje
                self._bigs = [ImageFont.truetype(font + "-Bold.ttf", n) for n in (14, 13, 12, 11, 10)]
                self._small = ImageFont.truetype(font + ".ttf", 12)
            except OSError:
                self._small = ImageFont.load_default()
                self._bigs = [self._small]
            log.info("OLED fundet (%s paa 0x%02X)", cfg.get("driver", "ssd1306"), int(cfg.get("address", 0x3C)))
        except Exception as e:
            log.warning("OLED ikke tilgaengelig (%s) - fortsaetter uden skaerm", e)
            self._dev = None

    def _fit(self, text, font):
        while text and self._dev.width - 2 < font.getlength(text):
            text = text[:-1]
        return text

    def _draw(self, lines, invert):
        if not self._dev:
            return
        from luma.core.render import canvas
        try:
            with canvas(self._dev) as draw:
                fg = "black" if invert else "white"
                if invert:
                    draw.rectangle(self._dev.bounding_box, fill="white")
                for i, text in enumerate(lines[:3]):
                    font = self._small
                    if i == 0:
                        font = next((f for f in self._bigs if f.getlength(str(text)) <= self._dev.width - 2),
                                    self._bigs[-1])
                    draw.text((1, [0, 24, 44][i]), self._fit(str(text or ""), font), font=font, fill=fg)
                if not invert:
                    draw.line((0, 18, self._dev.width, 18), fill="white")
        except Exception as e:
            log.warning("OLED-fejl: %s", e)

    def show(self, *lines, hold=None, invert=False):
        """Vis op til 3 linjer. hold=sek. -> derefter hvilebilledet."""
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            self._showing_idle = False
            self._draw(lines, invert)
            if hold:
                self._timer = threading.Timer(hold, self.idle)
                self._timer.daemon = True
                self._timer.start()

    def idle(self):
        with self._lock:
            self._timer = None
            self._showing_idle = True
            self._last_idle = self.idle_lines()
            self._draw(self._last_idle, False)

    def refresh_idle(self):
        """Tegn hvilebilledet igen, hvis det er aendret (fx online/offline)."""
        with self._lock:
            if self._showing_idle and self.idle_lines() != self._last_idle:
                self._last_idle = self.idle_lines()
                self._draw(self._last_idle, False)

    def clear(self):
        with self._lock:
            if self._timer:
                self._timer.cancel()
            if self._dev:
                try:
                    self._dev.clear()
                except Exception:
                    pass


class SimulatedHardware:
    """Tastatur i stedet for RFID/numpad, billedfil i stedet for kamera.

    En linje med et enkelt bogstav A-D = numpad-tast, alt andet = kort-UID
    (eller PIN, naar der bedes om PIN).
    """

    def __init__(self, hw):
        self._lines = queue.Queue()
        self._keys = queue.Queue()
        self.image_path = hw.get("sim_image")
        threading.Thread(target=self._stdin_loop, daemon=True).start()
        print("SIMULERING: skriv A/B (vaelg doer) eller et kort-UID (fx 04:A3:2F:1B) + Enter",
              flush=True)

    def _stdin_loop(self):
        for line in sys.stdin:
            line = line.strip().upper()
            if line in ("A", "B", "C", "D"):
                self._keys.put(line)
            elif line:
                self._lines.put(line)

    # RfidReader
    def read_uid(self):
        try:
            return self._lines.get_nowait()
        except queue.Empty:
            return None

    # Keypad
    def poll_key(self):
        try:
            return self._keys.get_nowait()
        except queue.Empty:
            return None

    def read_pin(self, timeout, on_change=None):
        print("SIMULERING: skriv PIN og tryk Enter", flush=True)
        try:
            return self._lines.get(timeout=timeout)
        except queue.Empty:
            return None

    # Camera
    def capture_jpeg(self):
        if not self.image_path:
            return b""
        with open(self.image_path, "rb") as f:
            return f.read()


class SimulatedRelay:
    def __init__(self, name):
        self._name = name

    def open_for(self, seconds):
        print(f"SIMULERING: {self._name} LED TAENDT (aaben) i {seconds} s", flush=True)

    def blink(self, times, **_):
        print(f"SIMULERING: {self._name} LED blinker {times}x", flush=True)

    def close(self):
        pass


# ---------------------------------------------------------------------------
# MQTT - een forbindelse pr. doer
# ---------------------------------------------------------------------------

def make_client(client_id):
    import paho.mqtt.client as mqtt
    try:
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id, clean_session=True)
    except AttributeError:   # paho-mqtt 1.x
        return mqtt.Client(client_id, clean_session=True)


class DoorLink:
    """MQTT-forbindelsen og laasen (LED'en) for een doer."""

    def __init__(self, cfg, device_id, relay, check_only=False, name=None, display=None):
        self.cfg = cfg
        self.device_id = device_id
        self.name = name or device_id
        self.display = display
        self.relay = relay
        self.check_only = check_only
        self.base = f'{cfg["mqtt"]["topic_prefix"]}/{device_id}'
        self.response_timeout = cfg["behaviour"]["response_timeout"]
        self._pending = {}                 # request_id -> (Event, [svar])
        self._pending_lock = threading.Lock()
        self.connected = threading.Event()
        self.client = self._build_client()

    def _build_client(self):
        m = self.cfg["mqtt"]
        # clean_session=True: kommandoer sendt mens doeren var offline leveres
        # IKKE senere. Et "open" fra i gaar maa ikke aabne doeren i dag.
        c = make_client(f"{self.device_id}-{uuid.uuid4().hex[:6]}")
        c.username_pw_set(m["username"], m["password"])
        # Verificerer brokerens certifikat mod egen CA OG hostname/IP (SAN)
        c.tls_set(ca_certs=m["ca_file"], cert_reqs=ssl.CERT_REQUIRED,
                  tls_version=ssl.PROTOCOL_TLS_CLIENT)
        if not self.check_only:
            c.will_set(f"{self.base}/status", json.dumps({"online": False}), qos=1, retain=True)
        c.reconnect_delay_set(min_delay=1, max_delay=30)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        return c

    def _on_connect(self, c, userdata, flags, rc, *args):
        if rc != 0:
            log.error("[%s] MQTT-login afvist (rc=%s) - tjek brugernavn/password", self.device_id, rc)
            return
        log.info("[%s] Forbundet til %s som %s", self.device_id,
                 self.cfg["mqtt"]["host"], self.cfg["mqtt"]["username"])
        c.subscribe([(f"{self.base}/response", 1), (f"{self.base}/command", 1)])
        if not self.check_only:
            c.publish(f"{self.base}/status", json.dumps({"online": True}), qos=1, retain=True)
        self.connected.set()

    def _on_disconnect(self, c, userdata, rc, *args):
        self.connected.clear()
        if rc != 0:
            log.warning("[%s] Mistede forbindelsen (rc=%s) - forsoeger igen", self.device_id, rc)

    def _on_message(self, c, userdata, msg):
        try:
            data = json.loads(msg.payload.decode())
        except (ValueError, UnicodeDecodeError):
            log.warning("Ugyldig besked paa %s", msg.topic)
            return
        if msg.topic.endswith("/response"):
            with self._pending_lock:
                waiter = self._pending.get(data.get("request_id"))
            if waiter:
                waiter[1].append(data)
                waiter[0].set()
        elif msg.topic.endswith("/command"):
            if data.get("action") == "open":
                seconds = int(data.get("open_seconds", 5))
                log.info("[%s] Fjernaabning i %s s", self.device_id, seconds)
                self.relay.open_for(seconds)
                if self.display:
                    self.display.show("ÅBNET AF SUPPORT", self.name, f"Åben i {seconds} s", hold=seconds)
            else:
                log.warning("[%s] Ukendt kommando: %s", self.device_id, data.get("action"))

    def connect(self):
        m = self.cfg["mqtt"]
        self.client.connect_async(m["host"], m["port"], keepalive=m["keepalive"])
        self.client.loop_start()

    def ask(self, request):
        """Send request og vent paa svaret med samme request_id. None = timeout."""
        rid = uuid.uuid4().hex[:12]
        request["request_id"] = rid
        event, box = threading.Event(), []
        with self._pending_lock:
            self._pending[rid] = (event, box)
        try:
            started = time.monotonic()
            self.client.publish(f"{self.base}/request", json.dumps(request), qos=1)
            if not event.wait(self.response_timeout):
                return None
            log.info("[%s] Svar paa %d ms", self.device_id, (time.monotonic() - started) * 1000)
            return box[0]
        finally:
            with self._pending_lock:
                self._pending.pop(rid, None)

    def stop(self):
        self.relay.close()
        try:
            self.client.publish(f"{self.base}/status", json.dumps({"online": False}),
                                qos=1, retain=True).wait_for_publish(2)
        except Exception:
            pass
        self.client.loop_stop()
        self.client.disconnect()


# ---------------------------------------------------------------------------
# Controller - een RFID-laeser/numpad/kamera, en eller flere doere
# ---------------------------------------------------------------------------

def door_list(cfg):
    """[{"device_id", "key", "led_pin", "name"}]. Uden "doors" = een doer (gammelt format)."""
    doors = cfg.get("doors") or [{"device_id": cfg["device_id"], "key": "A",
                                  "led_pin": cfg["hardware"]["relay_pin"]}]
    fallback = cfg["hardware"].get("relay_pin")
    return [{"device_id": d["device_id"], "key": str(d["key"]).upper(),
             "led_pin": d.get("led_pin", fallback), "name": d.get("name") or d["device_id"]}
            for d in doors]


class Controller:
    def __init__(self, cfg, links, rfid, keypad, camera, display=None, deny_led=None):
        self.beh = cfg["behaviour"]
        self.links = links                       # key ("A"/"B") -> DoorLink
        self.default_key = next(iter(links))
        self.rfid, self.keypad, self.camera = rfid, keypad, camera
        self.display = display or Display({})
        self.deny_led = deny_led                 # faelles roed LED (None = blink doerens LED)
        self.display.idle_lines = self._idle_lines
        self._stop = threading.Event()

    def _idle_lines(self):
        offline = [l.name for l in self.links.values() if not l.connected.is_set()]
        if offline:
            return ("OFFLINE", "Ingen forbindelse", ", ".join(offline))
        keys = "/".join(self.links)
        return ("LockdIn", f"Tryk {keys}" if len(self.links) > 1 else "Klar", "og scan kort")

    def _deny(self, link, reason):
        log.info("[%s] AFVIST: %s", link.device_id, reason)
        if self.deny_led:
            self.deny_led.open_for(self.beh.get("deny_seconds", 3))
        else:
            link.relay.blink(3)
        self.display.show("ADGANG NÆGTET", link.name, REASON_TEXT.get(reason, reason or ""),
                          hold=4, invert=True)

    def handle_card(self, link, card_uid):
        if not link.connected.is_set():
            log.warning("[%s] Kort %s laest, men ingen forbindelse", link.device_id, card_uid)
            self._deny(link, "offline")
            return
        self.display.show(link.name, "Kig i kameraet", "Tjekker...")
        image = self.camera.capture_jpeg()
        if image and len(image) <= MAX_IMAGE_BYTES:
            reply = link.ask({"card_uid": card_uid, "method": "face_rfid",
                              "image": base64.b64encode(image).decode()})
        else:
            reply = {"granted": False, "reason": "bad_image"}

        if reply and not reply["granted"] and reply.get("reason") in self.beh["pin_fallback_reasons"]:
            log.info("[%s] Ansigt afvist (%s) - beder om PIN", link.device_id, reply["reason"])
            if not self.deny_led:
                link.relay.blink(2, on=0.4, off=0.2)     # "tast PIN" (OLED viser det ellers)
            why = REASON_TEXT.get(reply["reason"], reply["reason"])
            show_pin = lambda n: self.display.show(link.name, why, "PIN: " + "*" * n + "  (#=OK)")
            show_pin(0)
            pin = self.keypad.read_pin(self.beh["pin_timeout"], on_change=show_pin)
            if pin is None:
                log.info("[%s] Ingen PIN indtastet", link.device_id)
                self._deny(link, "no_pin_entered")
                return
            self.display.show(link.name, "Tjekker PIN...")
            reply = link.ask({"card_uid": card_uid, "method": "rfid_pin", "pin": pin})

        if reply is None:
            log.warning("[%s] Intet svar inden for %s s", link.device_id, self.beh["response_timeout"])
            self._deny(link, "timeout")
        elif reply["granted"]:
            seconds = int(reply.get("open_seconds") or 5)
            log.info("[%s] AABEN for %s i %s s", link.device_id, reply.get("user"), seconds)
            if self.deny_led:
                self.deny_led.close()
            link.relay.open_for(seconds)
            self.display.show("ADGANG GODKENDT", link.name, reply.get("user") or "", hold=seconds)
        else:
            self._deny(link, reply.get("reason"))

    def run(self):
        for link in self.links.values():
            link.connect()
        selected, selected_until = self.default_key, 0.0
        last_uid, last_at = None, 0.0
        select_timeout = self.beh.get("select_timeout", 10)
        self.display.idle()
        while not self._stop.is_set():
            now = time.monotonic()
            key = self.keypad.poll_key()
            if key in self.links:
                selected, selected_until = key, now + select_timeout
                log.info("Doer valgt: %s (%s)", key, self.links[key].device_id)
                if not self.deny_led:
                    self.links[key].relay.blink(1)
                self.display.show(f"{key}: {self.links[key].name}", "Scan kort", hold=select_timeout)
            elif selected != self.default_key and now > selected_until:
                selected = self.default_key
            self.display.refresh_idle()               # fx online -> offline

            uid = self.rfid.read_uid()
            if uid and (uid != last_uid or now - last_at > self.beh["card_cooldown"]):
                last_uid, last_at = uid, now
                link = self.links[selected]
                log.info("Kort laest: %s -> %s", uid, link.device_id)
                try:
                    self.handle_card(link, uid)
                except Exception:
                    log.exception("Fejl ved behandling af kort")
                    self.display.show("FEJL", link.name, "Prøv igen", hold=3)
                selected = self.default_key       # valget gaelder et kort
                last_at = time.monotonic()        # cooldown fra afsluttet forsoeg
            time.sleep(0.05)

    def stop(self, *_):
        self._stop.set()
        self.display.clear()
        for link in self.links.values():
            link.stop()


def build_status_leds(hw, simulate):
    """Faelles groen (aaben) og roed (naegtet) LED. (None, None) hvis ikke sat op."""
    if hw.get("led_green_pin") is None or hw.get("led_red_pin") is None:
        return None, None
    if simulate:
        return SimulatedRelay("GROEN"), SimulatedRelay("ROED")
    return Relay(int(hw["led_green_pin"])), Relay(int(hw["led_red_pin"]))


def build_links(cfg, simulate, check_only=False, display=None, green=None):
    hw = cfg["hardware"]
    links = {}
    for d in door_list(cfg):
        if check_only:
            relay = None
        elif green:
            relay = green                       # alle doere deler den groenne LED
        elif simulate:
            relay = SimulatedRelay(d["device_id"])
        else:
            relay = Relay(int(d["led_pin"]), hw.get("relay_active_high", True))
        links[d["key"]] = DoorLink(cfg, d["device_id"], relay, check_only=check_only,
                                   name=d["name"], display=display)
    return links


def check(cfg):
    """Forbindelsestest til Ansible: DNS, NSG, TLS-certifikat og login for hver doer.

    Sender ingen status, saa den koerende service ikke bliver meldt offline.
    (ACL-fejl kan ikke ses her: Mosquitto dropper afviste publish stille.)
    """
    links = build_links(cfg, simulate=True, check_only=True)
    rc = 0
    for link in links.values():
        try:
            link.connect()
            ok = link.connected.wait(15)
        except Exception as e:   # DNS-fejl o.l.
            print(f"FEJL [{link.device_id}]: {e}")
            ok = None
        link.client.loop_stop()
        link.client.disconnect()
        if ok:
            print(f'OK: TLS og login virker for {link.device_id} som {cfg["mqtt"]["username"]}')
        else:
            if ok is False:
                print(f'FEJL [{link.device_id}]: kunne ikke forbinde til {cfg["mqtt"]["host"]}:'
                      f'{cfg["mqtt"]["port"]} (NSG/mqtt_allowed_source, CA-certifikat eller login)')
            rc = 1
    return rc


def read_cards(cfg):
    """Vis UID'et paa hvert kort/brik, der holdes op - til registrering i admin-panelet."""
    rfid = RfidReader(cfg["hardware"])
    print("Hold et kort/brik op til laeseren (Ctrl+C for at stoppe)", flush=True)
    last = None
    while True:
        uid = rfid.read_uid()
        if uid and uid != last:
            print(f"Kort-UID: {uid}", flush=True)
        last = uid or last
        time.sleep(0.2)


def main():
    p = argparse.ArgumentParser(description="LockdIn doer-klient")
    p.add_argument("--config", default="/etc/lockdin/door.json")
    p.add_argument("--check", action="store_true", help="test forbindelsen og afslut")
    p.add_argument("--read-card", action="store_true", help="vis kort-UID'er og afslut med Ctrl+C")
    p.add_argument("--display-test", action="store_true", help="vis testtekst paa OLED'en og afslut")
    p.add_argument("--sim-image", help="billedfil til simulering")
    a = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with open(a.config) as f:
        cfg = json.load(f)

    if a.check:
        sys.exit(check(cfg))
    if a.display_test:
        hw = dict(cfg["hardware"])
        hw["display"] = dict(hw.get("display") or {}, enabled=True)
        d = Display(hw)
        if not d._dev:
            sys.exit(1)
        for lines, inv in ((("LockdIn", "Skærmtest", "æøå ÆØÅ 0123"), False),
                           (("ADGANG GODKENDT", "Hoveddør", "Neas"), False),
                           (("ADGANG NÆGTET", "Økonomi", "Ingen adgang"), True)):
            d.show(*lines, invert=inv)
            time.sleep(2)
        d.clear()
        print("OK: OLED virker")
        sys.exit(0)
    if a.read_card:
        try:
            read_cards(cfg)
        except KeyboardInterrupt:
            sys.exit(0)

    hw = cfg["hardware"]
    simulate = bool(hw.get("simulate"))
    if simulate:
        if a.sim_image:
            hw["sim_image"] = a.sim_image
        sim = SimulatedHardware(hw)
        rfid = keypad = camera = sim
    else:
        rfid, keypad, camera = RfidReader(hw), Keypad(hw), Camera(hw)

    display = Display(hw)
    green, red = build_status_leds(hw, simulate)
    links = build_links(cfg, simulate, display=display, green=green)
    ctl = Controller(cfg, links, rfid, keypad, camera, display, deny_led=red)
    signal.signal(signal.SIGTERM, lambda *_: (ctl.stop(), sys.exit(0)))
    try:
        ctl.run()
    except KeyboardInterrupt:
        ctl.stop()


if __name__ == "__main__":
    main()
