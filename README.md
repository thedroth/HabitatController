# Vivarium controller

A Raspberry Pi thermostat, hygrostat, and photoperiod timer for a reptile
enclosure. Heat and light run through TP-Link Kasa **dimmer** plugs (proportional
brightness/power); humidity runs through a plain Kasa **switch**. Each of
these is its own Wi-Fi device, plugged into an ordinary non-smart power strip
for physical distribution only — there's no shared "smart strip" anymore.

---

## Read this part first

**The Pi is not a safety device, and neither is your Wi-Fi.**

The control path is Pi → router → dimmer/switch. Any link in that chain can
fail with a heat source latched at some nonzero brightness. When that happens
this software cannot help you, because the only way it has to reduce power is
the link that just died.

So the build needs a layer that doesn't depend on software, the network, or
the Pi being alive:

```
mains ──> Kasa dimmer plug ──> [ mechanical thermostat ] ──> heat source
                                    set 4-5 °C above your
                                    highest target; opens
                                    on its own, talks to nothing
```

A dumb bimetallic or capillary thermostat in series with each heat source,
plus a thermal fuse on any heat mat. Roughly $20 per heat source. It is the
only part of this build that still works when everything else is broken —
including the case where a dimmer's brightness gets stuck instead of its
relay, which a downstream mechanical cutout doesn't care about either way.

Two more things worth doing:

- **Give every device a DHCP reservation.** Each outlet now connects to its
  own IP independently; a lease change is otherwise an outage for that one
  device, with no strip-level fallback to notice.
- **Set each device's power-restore behaviour in the Kasa app** so a power cut
  doesn't bring the heat back at full brightness, or leave it off all night.

## What a dimmer plug buys you (and what it doesn't)

Unlike the switched-strip approach, the heat and light loops here are
**proportional**: output ramps from full brightness down to 0 over
`proportional_range` degrees of error, instead of snapping on and off around
a hysteresis band. That's a materially flatter temperature curve for the same
hardware.

It is still not a PID and still not true analog control:

- **It's phase-cut dimming, not a rheostat.** Cheap dimmer plugs (KP405,
  HS220) buzz, flicker, or fail to fire at all below roughly 8–10% — hence
  `min_level`, which floors any nonzero output there rather than asking the
  hardware to do something it can't. "Cheap dimmer plugs" is what's actually
  going into a reptile enclosure, so this default is set for reliability, not
  extracted resolution.
- **The slew limit (`ramp_pct_per_cycle`) is deliberate**, not a missing
  feature. A heat lamp filament and a dimmer's internal switching both
  tolerate a bounded change per cycle far better than a jump straight from
  8% to 100%.
- **Never dim UVB.** Mercury-vapour and most fluorescent UVB ballasts either
  ignore a dimming signal or degrade in ways that quietly wreck the UV
  output while the visible light looks fine. `config.yaml` puts UVB on a
  plain switch outlet for exactly this reason — check that against whatever
  bulb you actually have before wiring anything.

## Layout

| File | Role |
|---|---|
| `config.yaml` | every setpoint, schedule, and device mapping |
| `vivarium/config.py` | typed loader, validates at startup |
| `vivarium/sensors.py` | SHT4x / SHT31D / DS18B20 / MLX90614 + median filter + fault detection |
| `vivarium/outlets.py` | Kasa driver: per-device connect/reconnect, dimming + slew limiting, anti-short-cycle |
| `vivarium/control.py` | proportional dimmer loops, hysteresis switch loops, photoperiod (with optional sunrise/sunset ramp) |
| `vivarium/storage.py` | SQLite history |
| `vivarium/notify.py` | throttled ntfy push alerts |
| `vivarium/main.py` | the loop |

## Setup

```bash
sudo apt install python3-venv
git clone <your repo> /opt/vivarium-controller
cd /opt/vivarium-controller
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Enable the buses in `/boot/firmware/config.txt`:

```
dtparam=i2c_arm=on
dtoverlay=w1-gpio,gpiopin=4
```

Then find your hardware:

```bash
i2cdetect -y 1                 # SHT4x at 0x44, MLX90614 at 0x5a
ls /sys/bus/w1/devices/        # DS18B20 IDs, e.g. 28-0000079c0d1a
.venv/bin/kasa discover        # IP and model of each dimmer/switch on the network
```

Give each dimmer and switch its own DHCP reservation, then put its IP into
`config.yaml` under the matching entry in `outlets:` — there's no alias
lookup on a parent strip anymore, so the `host:` field is the only thing
that finds each device.

### Dry run first

Set every sensor `driver:` to `simulated` and point each outlet's `host:` at
its real IP, then watch brightness and switch state change with the heat
source and light unplugged from anything that actually generates heat. Then
swap in the real sensor drivers and run for 48 hours with an independent
thermometer inside the enclosure before an animal goes in.

```bash
.venv/bin/python -m vivarium.main -c config.yaml
```

### Run it as a service

```bash
sudo useradd -r -s /usr/sbin/nologin vivarium
sudo chown -R vivarium /opt/vivarium-controller
sudo cp vivarium-controller.service /etc/systemd/system/
sudo systemctl enable --now vivarium-controller
journalctl -u vivarium-controller -f
```

`WatchdogSec=45` means systemd restarts the process if the control loop stops
pinging. Also enable the Pi's hardware watchdog (`dtparam=watchdog=on` plus
`RuntimeWatchdogSec=15` in `/etc/systemd/system.conf`) so a kernel hang
reboots the board rather than freezing the relays.

## How the control logic behaves

- **Dimmer outlets (heat, light) are proportional.** Output ramps from
  `max_level` down to 0 over `proportional_range` degrees of error — full
  brightness `proportional_range` below target, tapering to 0 at target —
  rather than snapping fully on and off. `min_level` floors any nonzero
  output at whatever the hardware can reliably fire at, and
  `ramp_pct_per_cycle` caps how fast brightness is allowed to change in one
  cycle.
- **Switch outlets (UVB, humidity) use hysteresis with a hold band**, same as
  before: on below `target - hysteresis/2`, off above `target +
  hysteresis/2`, holding previous state in between.
- **Day and night are separate targets** for every loop, so the night drop
  happens automatically outside the photoperiod window. The basking-light
  loop's night target is set far below anything reachable, which is what
  keeps the lamp dark at night without a separate on/off rule.
- **`hard_max` overrides everything.** Cross it and the outlet is forced to
  0 / off and an alarm fires, regardless of the proportional or hysteresis
  calculation.
- **Sensor fault means fail open**, per outlet's own policy. Any outlet with
  `off_on_fault: true` is switched off when its sensor stops producing
  trustworthy readings — "trustworthy" excludes the DS18B20's 85.0 °C
  power-on artifact and anything outside the configured plausible range.
  Light and UVB default to `off_on_fault: false`, since a dead temperature
  probe is no reason to blind the animal or blank the light.
- **The fogger is burst-limited.** `max_on_s` caps a single run and
  `cooldown_s` forces a drying interval afterward. Chronically damp substrate
  causes respiratory infection and scale rot far more often than briefly low
  humidity causes anything.
- **Each outlet's availability is tracked independently.** A dimmer losing
  Wi-Fi is a separate alarm from the humidity switch losing Wi-Fi; the
  affected outlet freezes in its last state and you get a per-device push
  when it drops and when it comes back.

## Data

Everything lands in SQLite (`readings`, `outlet_states`, `events`), pruned to
400 days. Point Grafana at it, or query directly:

```sql
SELECT ts, value FROM readings
WHERE sensor = 'warm_air' AND ts > datetime('now', '-1 day')
ORDER BY ts;
```

Put the database on a USB SSD if you can. Continuous small writes are what
kills SD cards.

## Alerts

`notify.enabled: true` plus an ntfy topic URL gets you push notifications for
hard-limit breaches, sensor faults, and strip disconnects. Pick a long random
topic name — on the public ntfy.sh server, the topic *is* the password.

Alerts are throttled per key (default 15 minutes) so a probe failing every ten
seconds doesn't bury the one message you needed to see.

## Things not built yet, in rough priority order

1. **A countdown deadman on the strip.** Kasa supports countdown rules; the Pi
   could refresh a "turn off in 30 minutes" countdown each cycle so a dead Pi
   eventually drops the heat by itself. Real defence in depth, but check that
   your firmware exposes it before relying on it.
2. A small web dashboard or Grafana provisioning.
3. Seasonal setpoint ramping for species that cycle.
