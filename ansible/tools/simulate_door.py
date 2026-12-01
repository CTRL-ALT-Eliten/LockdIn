#!/usr/bin/env python3
"""
Simuleret doer-enhed - test adgangs-servicen uden Raspberry Pi.

Sender en adgangsanmodning som doeren ville goere og venter paa svaret.
Ansigtet sendes som et JPEG/PNG (--image), praecis som Pi'ens kamera goer -
serveren finder ansigtet og laver embeddingen.

Paa VM'en (lokal listener, doer-brugerens login):
  python3 /opt/lockdin/simulate_door.py --user iot_device --password '...' \\
      --device door-hoveddoer --card 04:A3:2F:1B --pin 1234

Fra en laptop/Pi (TLS paa 8883, kraever mqtt-ca.crt):
  python3 simulate_door.py --host <mqtt_host> --port 8883 --cafile mqtt-ca.crt ...

Eksempler:
  --card 04:A3:2F:1B --pin 1234            RFID + PIN
  --card 04:A3:2F:1B --image mette.jpg     RFID + ansigt
  --enroll 1 --image mette.jpg             tilmeld ansigtet i billedet til bruger 1
  --listen                                 vis kommandoer (fjernaabning) til doeren
"""

import argparse
import base64
import json
import ssl
import sys
import threading
import time
import uuid

RC_TEXT = {1: "forkert protokolversion", 2: "ugyldigt client-id", 3: "broker utilgaengelig",
           4: "forkert brugernavn eller password", 5: "ikke autoriseret (login afvist)"}


def read_image(path):
    """Billedfil -> base64-tekst til MQTT-beskeden (samme format som Pi'en)."""
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()


def main():
    import paho.mqtt.client as mqtt

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--cafile", help="CA-certifikat -> TLS")
    p.add_argument("--user", required=True)
    p.add_argument("--password", required=True)
    p.add_argument("--device", default="door-hoveddoer")
    p.add_argument("--card")
    p.add_argument("--pin")
    p.add_argument("--image", help="JPEG/PNG med ansigtet (som Pi-kameraet ville tage)")
    p.add_argument("--enroll", type=int, metavar="USER_ID", help="send --image som tilmelding til bruger")
    p.add_argument("--listen", action="store_true", help="lyt efter kommandoer til doeren")
    p.add_argument("--timeout", type=float, default=10)
    p.add_argument("-v", "--verbose", action="store_true", help="vis paho's egen log (connect, publish, suback ...)")
    a = p.parse_args()
    if a.enroll is not None and not a.image:
        p.error("--enroll kraever --image")

    base = f"iot/door/{a.device}"
    request_id = uuid.uuid4().hex[:8]
    got_reply = threading.Event()
    state = {"error": None, "publish": None, "sent_at": 0.0}

    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, f"sim-{a.device}-{request_id}")
    except AttributeError:  # paho-mqtt 1.x
        client = mqtt.Client(f"sim-{a.device}-{request_id}")
    client.username_pw_set(a.user, a.password)
    if a.cafile:
        client.tls_set(ca_certs=a.cafile, tls_version=ssl.PROTOCOL_TLS_CLIENT)
    if a.listen:
        # Som en rigtig doer: broker melder "offline", hvis forbindelsen doer
        client.will_set(f"{base}/status", json.dumps({"online": False}), qos=1, retain=True)
    if a.verbose:
        client.on_log = lambda c, u, level, buf: print(f"   [paho] {buf}")

    def on_connect(c, userdata, flags, rc, *args):
        # sys.exit() her ville kun stoppe paho's traad - fejlen skal tilbage til main
        if rc != 0:
            state["error"] = f"MQTT-login afvist (rc={rc}: {RC_TEXT.get(rc, 'ukendt')})"
            got_reply.set()
            return
        print(f"Forbundet til {a.host}:{a.port} som {a.user}")
        c.subscribe(f"{base}/response", qos=1)
        c.subscribe(f"{base}/command", qos=1)
        if a.listen:
            c.publish(f"{base}/status", json.dumps({"online": True}), qos=1, retain=True)

        if a.enroll is not None:
            state["publish"] = c.publish(f"{base}/enroll", json.dumps(
                {"user_id": a.enroll, "image": read_image(a.image)}), qos=1)
            print(f"Tilmelding sendes: {a.image} -> bruger {a.enroll}")
            got_reply.set()
        elif a.card:
            req = {"request_id": request_id, "card_uid": a.card}
            if a.image:
                req.update(method="face_rfid", image=read_image(a.image))
            else:
                req.update(method="rfid_pin", pin=a.pin or "")
            state["sent_at"] = time.monotonic()
            state["publish"] = c.publish(f"{base}/request", json.dumps(req), qos=1)
            print(f"-> {a.device}: kort {a.card} via {req['method']}")

    def on_message(c, userdata, msg):
        data = json.loads(msg.payload)
        if msg.topic.endswith("/response") and data.get("request_id") == request_id:
            rtt = (time.monotonic() - state["sent_at"]) * 1000
            if data["granted"]:
                print(f"<- AABN i {data['open_seconds']} s  ({data['user']})  [{rtt:.0f} ms rundtur]")
            else:
                print(f"<- AFVIST: {data['reason']}  [{rtt:.0f} ms rundtur]")
            got_reply.set()
        elif msg.topic.endswith("/command"):
            print(f"<- kommando: {data}")

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(a.host, a.port, keepalive=30)
    client.loop_start()
    rc = 0
    try:
        if a.listen:
            print(f"Lytter paa {base}/command (Ctrl+C for at stoppe)")
            while True:
                time.sleep(1)
        elif not got_reply.wait(a.timeout):
            if state["publish"] is None:
                print("Intet svar - forbindelsen blev aldrig oprettet (koer med -v)")
            elif not state["publish"].is_published():
                print("Intet svar - anmodningen blev ikke bekraeftet af brokeren (koer med -v)")
            else:
                print("Intet svar - brokeren modtog anmodningen, men lockdin-access svarede ikke "
                      "(ACL? sudo journalctl -u lockdin-access)")
            rc = 1
        elif state["error"]:
            print(state["error"])
            rc = 2
        elif a.enroll is not None:
            # Et billede paa ~500 KB tager tid over nettet - vent paa PUBACK foer disconnect
            state["publish"].wait_for_publish(timeout=a.timeout)
            print("Tilmelding modtaget af brokeren" if state["publish"].is_published()
                  else "Tilmelding blev IKKE bekraeftet af brokeren")
        time.sleep(0.2)
    except KeyboardInterrupt:
        if a.listen:
            client.publish(f"{base}/status", json.dumps({"online": False}), qos=1, retain=True).wait_for_publish()
    finally:
        client.loop_stop()
        client.disconnect()
    sys.exit(rc)


if __name__ == "__main__":
    main()
