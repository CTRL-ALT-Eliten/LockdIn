# LockdIn – Ansible til dør-enhederne

Ruller dør-klienten ud på Raspberry Pi 5 (Raspberry Pi OS Bookworm, 64-bit).
Pi'en er en tynd klient: den læser kort, tager et billede eller beder om PIN og
spørger adgangs-servicen på Azure-VM'en over MQTT/TLS (8883). Den åbner kun på
et svar fra serveren. Hvis der ikke kommer et svar, forbliver døren låst.

```
Pi 5 (RFID, numpad, kamera, relæ)  ── MQTT/TLS 8883 ──▶  Mosquitto på VM  ──▶  lockdin-access  ──▶  MariaDB
```

Emner og beskedformat er de samme som i `Terraform/services/access_service/README.md`
(`iot/door/<device_id>/request|response|status|command|enroll`).

## Struktur

```
ansible.cfg
site.yml                      udrulning til alle døre
fetch_ca.yml                  henter mqtt-ca.crt fra VM'en til files/
inventory/
  hosts.yml                   døre (navn = device_id) + VM'en
  group_vars/all.yml          mqtt_host, mqtt_port
  group_vars/doors/vars.yml   MQTT-bruger, overskrivning af hardware-værdier
  group_vars/doors/vault.yml.example   -> vault.yml (krypteret)
  host_vars/<dør>/vars.yml    dør-specifikt (per-dør login, afvigende pins)
roles/lockdin_door/
  defaults/main.yml           alle variabler med standardværdier (pins, timeouts)
  tasks/main.yml              pakker, bruger, venv, script, cert, config, systemd, test
  tasks/hardware.yml          SPI + kamera i /boot/firmware/config.txt (+ genstart)
  templates/door.json.j2      /etc/lockdin/door.json (0640 root:lockdin)
  templates/lockdin-door.service.j2
  files/door.py               dør-klienten
```

## Det, I skal udfylde (fra Terraform)

| Hvad | Hvor | Kilde |
|---|---|---|
| `mqtt_host` | `inventory/group_vars/all.yml` | `terraform output -raw mqtt_host` |
| `vault_mqtt_password` | `inventory/group_vars/doors/vault.yml` | `mqtt_password` i `terraform.tfvars` |
| `mqtt_username` | `group_vars/doors/vars.yml` | `mqtt_username` i tfvars (standard `iot_device`) |
| Pi'ernes IP + bruger | `inventory/hosts.yml` | jeres netværk / Raspberry Pi Imager |
| VM-IP + admin-bruger | `inventory/hosts.yml` (`lockdin_vm`) | `terraform output public_ip_address`, `admin_username` |
| Pins | `roles/lockdin_door/defaults/main.yml` (overskriv i `group_vars`) | jeres ledninger |

**Brug DNS-navnet, ikke IP'en.** `dns_label` er sat i Terraform, så VM'en hedder
`lockdin-zealand.swedencentral.cloudapp.azure.com`. Navnet følger med, hvis IP'en skifter.
**Når VM'en genskabes** (enhver ændring i cloud-init), får brokeren dog en ny CA. Så skal I køre
`ansible-playbook fetch_ca.yml` og derefter `site.yml` igen. Databasen er også ny.

**Vigtigt: NSG'en.** Port 8883 er kun åben for `mqtt_allowed_source` (tom = `admin_source_ip`).
Pi'ens **offentlige** IP skal med, ellers fejler forbindelsestesten med timeout.
Variablen tager kun én CIDR, så døre på forskellige netværk kræver en ændring i Terraform.

## Kørsel

```bash
cd ansible
cp inventory/group_vars/doors/vault.yml.example inventory/group_vars/doors/vault.yml
$EDITOR inventory/group_vars/doors/vault.yml
ansible-vault encrypt inventory/group_vars/doors/vault.yml
head -1 inventory/group_vars/doors/vault.yml      # skal starte med $ANSIBLE_VAULT

ansible-playbook fetch_ca.yml                     # henter files/mqtt-ca.crt
ansible-playbook site.yml --ask-vault-pass        # alle døre
ansible-playbook site.yml --ask-vault-pass --limit door-oekonomi
```

Playbooken stopper med det samme, hvis `mqtt_host`/password stadig er `CHANGE_ME`,
eller hvis CA-certifikatet mangler. Til sidst kører den `door.py --check`, som
forbinder til brokeren med dørens login og verificerer certifikatet (inkl. IP/DNS i SAN).
**ACL-fejl kan ikke ses i testen**, fordi Mosquitto dropper afviste publish uden at sige det.
Brug `simulate_door.py` eller et rigtigt kort til at teste hele flowet.

Efter udrulning:

```bash
ssh <pi> sudo journalctl -u lockdin-door -f
```

## Flow på døren

1. Kort læses (MFRC522), UID formateres som `04:A3:2F:1B`.
2. Kameraet tager et JPEG (640×480, under 512 KB), og døren sender `method: face_rfid`.
3. Hvis serveren svarer `face_opt_out`, `no_face_enrolled`, `no_face_detected`,
   `face_mismatch` eller `bad_image`, beder døren om PIN (cifre, `#` afslutter, `*` sletter),
   og sender `method: rfid_pin`.
4. Er svaret `granted: true`, aktiveres relæet i `open_seconds`.
   Hvis der ikke kommer et svar inden for 10 s, er det en afvisning.
5. `command` → `open` åbner (fjernsupport). Ansigter tilmeldes kun via admin-panelet.
6. `status` sendes retained med `{"online": true}`. LWT er `{"online": false}`.

`clean_session=True` er valgt med vilje: et `open`, der blev sendt, mens døren var
offline, skal ikke leveres og åbne døren timer senere.

## PoC: to døre på én Pi (A/B + LED)

I demoen betjener én Pi begge døre (`door_doors` i `host_vars/door-hoveddoer/vars.yml`).
Låsene er illustreret med LED'er: grøn (GPIO23) = hoveddør, rød (GPIO24) = økonomi.

- Tast **A** eller **B** på numpad'en (LED'en blinker 1 gang), og hold kortet op inden for 10 s.
  Uden valg bruges hoveddøren (A).
- LED lyser konstant = åben, 2 lange blink = tast PIN, 3 hurtige blink = afvist.
- Hver dør har sin egen MQTT-forbindelse, så serveren ser to selvstændige døre.

OLED-skærmen (128×64, I2C) viser dørvalg, "Kig i kameraet", PIN-felt, ADGANG GODKENDT/NÆGTET
med dør, navn og grund samt OFFLINE. Kobling: VCC → pin 17 (3.3V), GND → pin 9, SDA → pin 3,
SCL → pin 5. Mangler eller fejler skærmen, kører døren videre uden. Test:
`sudo -u lockdin LG_WD=/tmp /opt/lockdin-door/venv/bin/python /opt/lockdin-door/door.py --display-test`
(stop servicen først). Ses intet: `i2cdetect -y 1` skal vise `3c`.

Find UID'et på kort/brik, så det kan registreres på en bruger i admin-panelet:

```bash
sudo systemctl stop lockdin-door
sudo -u lockdin LG_WD=/tmp /opt/lockdin-door/venv/bin/python /opt/lockdin-door/door.py --read-card
sudo systemctl start lockdin-door
```

Demo: kortet = receptionist (hoveddør), brikken = økonomimedarbejder (hoveddør + økonomi).

## Test uden hardware

Sæt `door_simulate: true` i `group_vars/doors/vars.yml` (eller kør scriptet lokalt
med en kopi af `door.json`, hvor `"simulate": true`):

```bash
python3 roles/lockdin_door/files/door.py --config door.json --sim-image mette.jpg
# skriv et kort-UID + Enter, og derefter PIN + Enter, når den beder om det
```

## Per-dør MQTT-login (anbefalet, ikke lavet endnu)

Terraform opretter i dag én fælles dør-bruger (`iot_device`), og ACL'en i
`access_service.tf` bruger `iot/door/+/…`. Så kan en kompromitteret Pi skrive
anmodninger som **enhver** dør og læse **alle** dørenes kommandoer.

Løsningen er en bruger pr. dør med brugernavn = `device_id` og et `pattern` i ACL'en:

```
pattern write iot/door/%u/request
pattern write iot/door/%u/status
pattern write iot/door/%u/enroll
pattern read  iot/door/%u/response
pattern read  iot/door/%u/command
```

Det kræver en ændring i Terraform (`mosquitto_passwd` pr. dør og en ACL uden
`user iot_device`-blokken). På Ansible-siden skal I kun aktivere `mqtt_username: <dør>` i
`host_vars/<dør>/vars.yml` og lægge et `vault.yml` med `vault_mqtt_password` der.

## Kendte usikkerheder

- **RFID på Pi 5:** `mfrc522`-biblioteket bruger RPi.GPIO, som ikke virker på Pi 5.
  Rollen installerer `python3-rpi-lgpio` (drop-in). Det er ikke testet på rigtig hardware.
- **Pins** er placeholders. Relæet er sat til active-high. Mange billige relæmoduler er active-low.
- **CA-certifikatet** laves på ny, hver gang VM'en genskabes, og så skal `fetch_ca.yml` køres igen.
  Servercertifikatet udløber efter 365 dage.
