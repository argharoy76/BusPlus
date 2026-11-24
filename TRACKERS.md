# SIM GPS trackers (Little Spark IoT box and similar)

Besides the ESP32 + NEO-6M box (see `firmware/README.md`), BusPlus works with ready-made
**SIM-card GPS trackers**, like the Little Spark IoT / Bright Star IT box ("Trust Seal").
They have a SIM slot, an IMEI sticker, a GPS antenna and pins such as SOS, ADC, RLY (relay) and ACC (ignition),
and they send their position over **mobile data**, not Wi-Fi.

```
tracker (SIM + GPS)  --mobile data, TCP-->  busplus.online:5023  -->  BusPlus  -->  every live map
```

BusPlus understands the two most common tracker languages, **GT06** (most boards with SOS / ADC / RLY / ACC pins)
and **H02** (Sinotrack-style). It detects which one by itself. Data in any other language is shown in the backend
under **Unrecognised tracker data**, so support for it can be added.

## 1. What you need

| | |
|---|---|
| SIM card | any operator, **with a mobile internet pack** (data, not only minutes). Put it in the tracker before switching it on. |
| The SIM's phone number | to send set-up SMS to the tracker |
| The IMEI | 15 digits on the sticker inside the box |
| Power | the box's 12 V input from the bus (its battery keeps it running for a while without the bus) |

## 2. Open the tracker port on the server (once)

The trackers connect to port **5023** (TCP). BusPlus opens it by itself (`TRACKER_PORT` in `.env`, default 5023);
the server's firewall must let it through. In Hostinger's **Web console** (logged in as root):

```bash
ufw allow 5023/tcp
```

If you also use Hostinger's own firewall (hPanel → VPS → Security → Firewall), add a rule there:
accept, TCP, port 5023, from anywhere. New servers set up with `deploy/setup_server.sh` already allow it.

## 3. Add the tracker in the backend

Either:

- **Manually**: GPS devices → Add a device → *Manually* → Device type **SIM GPS tracker**, a name, the **IMEI**,
  the bus → **Add device**. The set-up SMS are shown straight away; or
- **Automatically**: just do step 4. When the tracker connects, it appears under *Automatically → Boxes asking to join*
  as **SIM tracker** with its IMEI. Check the IMEI against the sticker, choose the bus, **Approve**.

## 4. Point the tracker at BusPlus (SMS)

From your phone, send these SMS to the **tracker's SIM number**, one at a time, and wait for each reply.
The backend shows the same list with your server filled in (the device's **Control → Set-up SMS**).

| SMS | What it does |
|---|---|
| `APN,gpinternet#` | mobile data APN. Grameenphone `gpinternet`, Robi / Airtel `internet`, Banglalink `blweb`; other operators: ask them for the internet APN |
| `SERVER,1,busplus.online,5023,0#` | send positions to BusPlus (1 = a domain name; with an IP address use `SERVER,0,201.18.205.169,5023,0#`) |
| `TIMER,10,10#` | a position every 10 seconds (smooth on the maps) |
| `GPRSON,1#` | turn mobile data on (only some trackers need it) |
| `PARAM#` | check: the reply lists the server, port and APN |

Notes:

- Many trackers want a **password** in each SMS, e.g. `APN,123456,gpinternet#` or `SERVER,123456,1,busplus.online,5023,0#`.
  Common default passwords are `123456` and `000000`. The seller (Bright Star IT, 01729 389 621) can confirm.
- If GT06 commands get no reply at all, the tracker may be **H02 / Sinotrack** style:
  `8040000 busplus.online 5023` (server), `8030000 gpinternet` (APN), `RCONF` (check settings) - `0000` is the default password there.
- After the SMS, the tracker connects within a minute or two. In the backend its status turns to **Sending GPS**
  (outdoors; indoors it may only show *Searching for satellites*).

## 5. What the backend shows and controls

Each SIM tracker in **Connected devices** shows: status, satellites, battery %, GSM signal (0-4), ignition on/off,
"No bus power" when the 12 V is cut, and the latest alarm (for 10 minutes). New alarms also pop up at the bottom
of the screen while the backend is open.

**Control** (only while the tracker is connected):

| Button | Sends (GT06) | Notes |
|---|---|---|
| Locate now | `WHERE#` | the tracker answers with its position (shown under *Last reply*) |
| Report every N seconds | `TIMER,N,N#` | 5 - 3600 s; 10 s is a good value for a bus |
| Cut engine | `RELAY,1#` | only if the RLY pin is wired to the bus. Needs typing **CUT**, and is refused while the bus moves faster than 5 km/h |
| Restore engine | `RELAY,0#` | |
| Reboot | `RESET#` | the tracker is offline for about a minute |
| Command | anything you type, e.g. `PARAM#`, `STATUS#` | the answer is shown under *Last reply* |

Clone boards sometimes use other command words (e.g. `DYD,000000#` / `HFYD,000000#` for the relay).
Change them in `content/rules.py` → `TRACKER_COMMANDS` if a button doesn't work.

**Box-open alarm**: the light sensor (LDR) inside the box is wired to one of the tracker's inputs, usually SOS.
When light reaches it (the box is opened) the tracker sends an alarm, shown as **SOS / box opened**.
Test it once with the lid open and check which alarm the backend shows.

**Remove from map / Show on map** works the same as for the ESP32 boxes.

## 6. Test without the real tracker

```
python app.py
python tools/simulate_gt06_tracker.py            (in a second terminal; --sos sends an SOS alarm after 20 s)
```

Approve it under *Automatically*, then try **Control**: the simulator prints the commands it receives and answers them.

## 7. Troubleshooting

| What you see | What to check |
|---|---|
| Nothing appears in the backend after the SMS | the SIM has a data pack; the APN is right (`PARAM#`); port 5023 is open (step 2); the tracker is switched on and its LEDs show GSM + GPS |
| "Unrecognised tracker data" appears | the tracker speaks another protocol: send the first bytes shown there to the developer |
| Status stays *Searching for satellites* | the GPS antenna must see the sky (under the windscreen, not under metal) |
| Commands say "not connected" | the tracker only keeps its line open while it has mobile data; wait for its next report |
| A command gets no reply | the board uses other command words: check its manual, then `content/rules.py` → `TRACKER_COMMANDS` |
