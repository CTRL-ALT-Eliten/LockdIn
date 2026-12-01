#!/usr/bin/env python3
"""
LockdIn doer-klient (Raspberry Pi 5).

Tynd klient: laeser RFID-kort, tager et billede (eller beder om PIN) og
spoerger adgangs-servicen paa VM'en over MQTT/TLS. Doeren traeffer ALDRIG
selv en beslutning - den aabner kun paa et svar eller en kommando fra
serveren. Ingen svar = ingen adgang (fail closed).

MQTT-emner (skal matche services/access_service/access_service.py):
  <prefix>/<device_id>/request   Pi -> service   {"request_id","card_uid","method",...}
  <prefix>/<device_id>/response  service -> Pi   {"request_id","granted","reason","user","open_seconds"}
  <prefix>/<device_id>/status    Pi -> service   {"online": bool} (retained + LWT)
  <prefix>/<device_id>/command   service -> Pi   {"action":"open"|"enroll_face", ...}
  <prefix>/<device_id>/enroll    Pi -> service   {"user_id", "image"}

Brug:
  door.py --config /etc/lockdin/door.json           normal drift (systemd)
  door.py --config /etc/lockdin/door.json --check   test TLS/login/ACL og afslut
Med "simulate": true i config laeses kort/PIN fra tastaturet og billedet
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
    """Laasen via relae. Standardtilstand = laast."""

    def __init__(self, hw):
        from gpiozero import OutputDevice
        self._dev = OutputDevice(hw["relay_pin"], active_high=hw["relay_active_high"],
                                 initial_value=False)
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

    def read_pin(self, timeout):
        """Tast cifre, afslut med '#'. '*' sletter. None ved timeout."""
        digits, last, deadline = "", None, time.monotonic() + timeout
        while time.monotonic() < deadline:
            key = self._scan()
            if key and key != last:
                if key == "#":
                    return digits
                if key == "*":
                    digits = ""
                elif key.isdigit() and len(digits) < 12:
                    digits += key
            last = key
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
        time.sleep(1)   # lad auto-eksponering falde paa plads

    def capture_jpeg(self):
        buf = io.BytesIO()
        self._cam.capture_file(buf, format="jpeg")
        return buf.getvalue()


class SimulatedHardware:
    """Tastatur i stedet for RFID/numpad, billedfil i stedet for kamera."""

    def __init__(self, hw):
        self._cards = queue.Queue()
        self.image_path = hw.get("sim_image")
        threading.Thread(target=self._stdin_loop, daemon=True).start()
        print("SIMULERING: skriv et kort-UID (fx 04:A3:2F:1B) og tryk Enter", flush=True)

    def _stdin_loop(self):
        for line in sys.stdin:
            if line.strip():
                self._cards.put(line.strip().upper())

    # RfidReader
    def read_uid(self):
        try:
            return self._cards.get_nowait()
        except queue.Empty:
            return None

    # Keypad
    def read_pin(self, timeout):
        print("SIMULERING: skriv PIN og tryk Enter", flush=True)
        try:
            return self._cards.get(timeout=timeout)
        except queue.Empty:
            return None

    # Camera
    def capture_jpeg(self):
        if not self.image_path:
            return b""
        with open(self.image_path, "rb") as f:
            return f.read()

    # Relay
    def open_for(self, seconds):
        print(f"SIMULERING: LAAS AABEN i {seconds} s", flush=True)

    def close(self):
        pass


# ---------------------------------------------------------------------------
# MQTT
# ---------------------------------------------------------------------------

def make_client(client_id):
    import paho.mqtt.client as mqtt
    try:
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id, clean_session=True)
    except AttributeError:   # paho-mqtt 1.x (Raspberry Pi OS Bookworm har 1.6)
        return mqtt.Client(client_id, clean_session=True)


class Door:
    def __init__(self, cfg, hw_parts, check_only=False):
        self.cfg = cfg
        self.check_only = check_only
        self.device_id = cfg["device_id"]
        self.base = f'{cfg["mqtt"]["topic_prefix"]}/{self.device_id}'
        self.rfid, self.keypad, self.camera, self.relay = hw_parts
        self.beh = cfg["behaviour"]
        self._pending = {}                 # request_id -> (Event, [svar])
        self._pending_lock = threading.Lock()
        self._stop = threading.Event()
        self._connected = threading.Event()
        self.client = self._build_client()

    # --- forbindelse ---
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
            log.error("MQTT-login afvist (rc=%s) - tjek brugernavn/password", rc)
            return
        log.info("Forbundet til %s som %s", self.cfg["mqtt"]["host"], self.cfg["mqtt"]["username"])
        c.subscribe([(f"{self.base}/response", 1), (f"{self.base}/command", 1)])
        if not self.check_only:
            c.publish(f"{self.base}/status", json.dumps({"online": True}), qos=1, retain=True)
        self._connected.set()

    def _on_disconnect(self, c, userdata, rc, *args):
        self._connected.clear()
        if rc != 0:
            log.warning("Mistede forbindelsen til brokeren (rc=%s) - forsoeger igen", rc)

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
            # Koeres i egen traad, saa kameraet ikke blokerer MQTT-loopet
            threading.Thread(target=self._handle_command, args=(data,), daemon=True).start()

    def connect(self):
        m = self.cfg["mqtt"]
        self.client.connect_async(m["host"], m["port"], keepalive=m["keepalive"])
        self.client.loop_start()

    # --- kommandoer fra serveren ---
    def _handle_command(self, cmd):
        action = cmd.get("action")
        if action == "open":
            seconds = int(cmd.get("open_seconds", 5))
            log.info("Fjernaabning i %s s", seconds)
            self.relay.open_for(seconds)
        elif action == "enroll_face":
            image = self.camera.capture_jpeg()
            if not image or len(image) > MAX_IMAGE_BYTES:
                log.warning("Tilmelding: intet/for stort billede (%d bytes)", len(image))
                return
            self.client.publish(f"{self.base}/enroll", json.dumps({
                "user_id": cmd.get("user_id"),
                "image": base64.b64encode(image).decode()}), qos=1)
            log.info("Tilmeldingsbillede sendt for bruger %s", cmd.get("user_id"))
        else:
            log.warning("Ukendt kommando: %s", action)

    # --- adgangsanmodning ---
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
            if not event.wait(self.beh["response_timeout"]):
                return None
            log.info("Svar paa %d ms", (time.monotonic() - started) * 1000)
            return box[0]
        finally:
            with self._pending_lock:
                self._pending.pop(rid, None)

    def handle_card(self, card_uid):
        if not self._connected.is_set():
            log.warning("Kort %s laest, men ingen forbindelse - afvist", card_uid)
            return
        image = self.camera.capture_jpeg()
        if image and len(image) <= MAX_IMAGE_BYTES:
            reply = self.ask({"card_uid": card_uid, "method": "face_rfid",
                              "image": base64.b64encode(image).decode()})
        else:
            reply = {"granted": False, "reason": "bad_image"}

        if reply and not reply["granted"] and reply.get("reason") in self.beh["pin_fallback_reasons"]:
            log.info("Ansigt afvist (%s) - beder om PIN", reply["reason"])
            pin = self.keypad.read_pin(self.beh["pin_timeout"])
            if pin is None:
                log.info("Ingen PIN indtastet")
                return
            reply = self.ask({"card_uid": card_uid, "method": "rfid_pin", "pin": pin})

        if reply is None:
            log.warning("Intet svar fra serveren inden for %s s - afvist", self.beh["response_timeout"])
        elif reply["granted"]:
            log.info("AABEN for %s i %s s", reply.get("user"), reply.get("open_seconds"))
            self.relay.open_for(int(reply.get("open_seconds") or 5))
        else:
            log.info("AFVIST: %s", reply.get("reason"))

    def run(self):
        self.connect()
        last_uid, last_at = None, 0.0
        while not self._stop.is_set():
            uid = self.rfid.read_uid()
            now = time.monotonic()
            if uid and (uid != last_uid or now - last_at > self.beh["card_cooldown"]):
                last_uid, last_at = uid, now
                log.info("Kort laest: %s", uid)
                try:
                    self.handle_card(uid)
                except Exception:
                    log.exception("Fejl ved behandling af kort")
            time.sleep(0.1)

    def stop(self, *_):
        self._stop.set()
        self.relay.close()
        try:
            self.client.publish(f"{self.base}/status", json.dumps({"online": False}),
                                qos=1, retain=True).wait_for_publish(2)
        except Exception:
            pass
        self.client.loop_stop()
        self.client.disconnect()


def check(cfg):
    """Forbindelsestest til Ansible: DNS, NSG, TLS-certifikat og login.

    Sender ingen status, saa den koerende service ikke bliver meldt offline.
    (ACL-fejl kan ikke ses her: Mosquitto dropper afviste publish stille.)
    """
    door = Door(cfg, (None, None, None, None), check_only=True)
    try:
        door.connect()
    except Exception as e:   # DNS-fejl o.l. kommer allerede her
        print(f"FEJL: {e}")
        return 1
    ok = door._connected.wait(15)
    door.client.loop_stop()
    door.client.disconnect()
    if not ok:
        print(f'FEJL: kunne ikke forbinde til {cfg["mqtt"]["host"]}:{cfg["mqtt"]["port"]} '
              "(NSG/mqtt_allowed_source, CA-certifikat eller login - se journalctl)")
        return 1
    print(f'OK: TLS og login virker for {cfg["device_id"]} som {cfg["mqtt"]["username"]}')
    return 0


def main():
    p = argparse.ArgumentParser(description="LockdIn doer-klient")
    p.add_argument("--config", default="/etc/lockdin/door.json")
    p.add_argument("--check", action="store_true", help="test forbindelsen og afslut")
    p.add_argument("--sim-image", help="billedfil til simulering")
    a = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with open(a.config) as f:
        cfg = json.load(f)

    if a.check:
        sys.exit(check(cfg))

    hw = cfg["hardware"]
    if hw.get("simulate"):
        if a.sim_image:
            hw["sim_image"] = a.sim_image
        sim = SimulatedHardware(hw)
        parts = (sim, sim, sim, sim)
    else:
        parts = (RfidReader(hw), Keypad(hw), Camera(hw), Relay(hw))

    door = Door(cfg, parts)
    signal.signal(signal.SIGTERM, lambda *_: (door.stop(), sys.exit(0)))
    try:
        door.run()
    except KeyboardInterrupt:
        door.stop()


if __name__ == "__main__":
    main()
