# cec-mqtt-bridge

Raspberry Pi pretending to be an HDMI ARC sound system (CEC logical address 5) for a
Philips TV, so the TV forwards remote volume keys over CEC. The keys and the TV's power
state are bridged to MQTT. Audio itself goes TV → optical → legacy amplifier. See
README.md for the MQTT topics and env vars.

## Layout

- `assets/bridge.py`: the whole bridge (python-cec callbacks + paho-mqtt). The config
  comes only from env vars (`MQTT_*`, `CEC_*`); `config.default.ini` is not read.
- `Dockerfile`: multi-stage build on `debian:trixie` (Python 3.13). Builds the RPi
  userland (`/opt/vc`, legacy firmware CEC API), p8-platform and **the libcec fork**.
- `balena.yml`: the fleet release version. Bump it on every release.
- `run.sh` / `build.sh` / `restart.sh`: old plain-docker workflow (pre-balena).
- `assets/lircrc`, `config.default.ini`: unused leftovers.

## libcec fork (where the ARC protocol lives)

The Dockerfile clones `https://github.com/iasmanis/libcec` branch **`hdmi-arc`** at build
time. Local checkout: `../libcec`. Changes there only reach the device after they are
**pushed** and the image is rebuilt; bump `ENV LIBCEC_BUILD=` in the Dockerfile to bust
the layer cache.

ARC handling is in `src/libcec/implementations/CECCommandHandler.cpp` (`HandleCommand`
switch, `HandleSystemAudioArcStart/End`, `HandleRequestShortAudioDescriptors`,
`HandleSystemAudioModeRequest`). Gotcha: incoming commands are dispatched through the
**initiator's** handler (the TV's, which becomes `CPHCommandHandler` for Philips), not
through ours.

Python 3.13 fixes in the fork: `PyEval_CallObject` → `PyObject_CallObject` (SwigHelper.h),
`PyEval_InitThreads` guarded (libcec.i). The runtime image needs `libpython3.13`, because
the `_cec` module links against it. The build checks `import cec`.

## Deployment

- balena fleet `gh_iasmanis/cec-mqtt-bridge` (id 1774324), one raspberrypi3 (armv7hf)
  on balenaOS 2.95.
- Deploy: `balena push gh_iasmanis/cec-mqtt-bridge` (builds on balena's ARM builders from
  this directory, including uncommitted files). Test builds:
  `--draft`, then `balena release finalize <id>`.
- Roll back by pinning the fleet to an older release in the dashboard.
- Logs: `balena device logs <uuid>` (only the last ~1000 lines; DEBUG is very chatty, so
  filter with `grep -v CEC_LOG_DEBUG`).
- Git tags (`0.x.y`) trigger `.github/workflows/docker-build-on-tag.yml` → Docker Hub
  `ingemars/mqtt-audio-controller:<tag>` (linux/arm/v7). Not used by balena.
- Release habit: bump `balena.yml` version, commit, tag, push, `balena push`.

## Observed Philips TV CEC behaviour (from device logs, Dec 2026)

A good TV power-on handshake looks like this (05 = TV→us, 50 = us→TV, 5f = our broadcast):

```
0f:84:00:00:00     TV on (report physical address)  -> bridge publishes on, re-announces
5f:72:01 / 50:7e:01  bridge: Set System Audio Mode on / System Audio Mode Status on
05:83 -> 5f:84:10:00:05   give physical address (we are 1.0.0.0, HDMI 1 = ARC port)
05:7d -> 50:7e:01         give system audio mode status
05:c3 -> 50:c0            request ARC initiation -> initiate ARC
05:70:00:00 -> 5f:72:01   system audio mode request -> MUST be broadcast reply
05:a4:02:0a:06:07 -> 50:00:a4:03   SAD request (AC3, E-AC3, AAC, DTS) -> feature abort
                                   invalid operand (we only support LPCM; TV is fine with it)
05:c1                     ARC initiated
05:71 -> 50:7a:7f         give audio status (volume unknown)
05:44:41 / 05:44:42 / 05:8b:xx   volume up / down presses / releases
0f:36                     TV standby -> bridge publishes off
```

- With the old fork, the TV's `05:70` got no reply. The TV retried it twice, 5 s apart, and
  then gave up on the sound system. That was the "sometimes fails to connect" bug.
- The TV doesn't always get its standby broadcast through to us (e.g. while the bridge is
  restarting). So the bridge also polls `50:8f` (every 30 s while on, 5 s otherwise) and
  publishes changes from the `05:90:0x` reply (00 = on, 01/03 = standby).
- **`90:02` (standby → on) alone is not a power-on.** Background wakes (Dec 2026: 02:28,
  13:15, 15:43 local) reply `90:02` for 60–90 s with no `84` and no ARC handshake, then
  `90:01`. That was the "bogus TV on". A real power-on also replies `90:02` first, but
  then sends `84` (can be ~45 s later) and/or `90:00`; only those count as on. Each
  change in the raw 90 reply is logged, so check whether a background wake ever reports
  `90:00`.
- Do not announce on every `90:00` reply (libcec and the bridge poll regularly). Announce
  only on a standby→on transition (`handle_tv_power`).

## Bridge behaviour worth knowing

- Sending CEC from libcec callbacks is avoided: callbacks set `announce_request`, and the
  main loop sends (rate-limited to 5 s, deferred, never dropped).
- MQTT connects with `connect_async`, so a broker outage doesn't kill CEC (a restart
  re-registers the sound system and disturbs ARC).
- **Retained MQTT commands are ignored**: the broker used to hold a retained
  `media/cec/0/cmd = off` (from Node-RED's "TV off" node), which powered off the TV on
  every bridge restart. That node now publishes with retain off, and the retained
  message was cleared (Dec 2026); the guard stays as a safety net.
- **`media/cec/0` is published only on real changes.** The Node-RED flow toggles the amp
  (IR, idx 317) on *every* message on that topic, whatever the payload. The bridge
  subscribes to its own retained `media/cec/0` to learn what the broker holds, and
  `publish_tv_power()` (main loop, 2 s after connect) publishes only when the TV state
  differs. A restart or reconnect publishes nothing unless the state changed meanwhile.
  `cec/0/cmd on|off` no longer publishes the state itself: the TV's reply does.
- The TV state machine is `handle_tv_power(on, source)`. It logs each transition with its
  source (36 / 84 / poll reply), which is the evidence needed for spurious "TV on" events.
- Logging: libcec debug output, the `50:8f` polls and the `05:90` replies are hidden
  unless `CEC_DEBUG=1`, so the ~1000-line balena log buffer covers days, not minutes.
  MQTT user/password are masked.
- paho-mqtt 2.x (Debian package) with `CallbackAPIVersion.VERSION2`; `on_connect` takes 5
  args.

## Testing without hardware

There are no unit tests. To exercise the bridge logic, stub `cec` (a fake `ICECAdapter`
whose `Open()` replays `>> xx:yy` strings into the command callback) and run `bridge.py`
with `PYTHONPATH` pointing at the stub and `CEC_ENABLED=1`. For libcec, a syntax-only
compile works on macOS with the p8-platform headers
(`clang++ -std=c++11 -fsyntax-only -I include -I src/libcec -I <p8>/...`).

## Home automation side (frija, docker swarm)

- Services `domo` (Domoticz), `nodered`, `mqtt` (mosquitto, logs errors only).
  Inspect them with `ssh root@frija 'docker service logs domo'` (local time EET).
- Domoticz idx 185 "TV kontrole" is set On by Node-RED for each `media/cec/0 = on`. A
  Lua notify script sends a Pushover "TV turned on while parents are away". Only
  users/scripts set it Off, so a redundant On still fires the script. Switch history:
  `json.htm?type=command&param=getlightlog&idx=185`.
- Node-RED tab "TV control" (`609124bf.642aec`): `media/cec/0` goes through a filter node
  "TV state changed" (`rbe`, mode `rbei` = block unless the value changes, ignore the
  initial value) before "Amp Power Toggle", "Is TV On" and "Is TV Off". This stops
  retained replays on Node-RED reconnect/redeploy from toggling the amp or firing the
  Pushover alert. "Is TV Off" sets idx 185 Off, so Domoticz follows a remote power-off.
  "Remember TV state" stores the unfiltered state in flow context `tv_state`. The
  domoticz/out idx 185 Off → `media/cec/0/cmd off` path goes through "TV not known off"
  (`tv_state != off`), so the sync's own Off doesn't echo back to the TV.
  The admin API needs no auth inside the container:
  `docker exec <nodered> curl -s http://127.0.0.1:1880/flow/609124bf.642aec`
  (GET, then PUT the edited tab). Back up `/data/flows.json` first.
- The ~60 s "TV on" blips were Philips background wakes seen only as `90:02` (see above).

## Known leftovers / ideas

- The `on` command (`44:6D`) doesn't work on this TV.
- The bridge never sets libcec's audio status, so the TV always sees volume "unknown" (`7a:7f`).
- `cec_refresh()` and `CEC_DEVICES` are unused.
