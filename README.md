# Musicfig - Raspberry Pi fleet edition

> **This is a fork of [meltaxa/musicfig](https://github.com/meltaxa/musicfig)** (MIT), extended so that a
> LEGO Dimensions pad can live on every Raspberry Pi wall display in a house: tap a figure, and the room's
> screen wakes, a song plays on the panel or streams to that room's HomePod, or a film launches on the
> Apple TV. The same figure can do something different in every room.
>
> Everything in this fork was built with [Claude Code](https://claude.com/claude-code) working alongside the
> owner, in the open: each feature shipped through a branch, a pull request, an adversarial review pass and a
> test on real hardware before it was merged. The original project's documentation follows further down.

## What the fork adds

| Area | What it does |
| --- | --- |
| **Pi install recipe** | `scripts/pi/install.sh`: idempotent install on Raspberry Pi OS Lite (Bookworm/Trixie): dedicated `musicfig` system user, Python venv, systemd unit, udev rule for the pad, config in `/etc/musicfig`, music and logs in `/var/lib/musicfig`. Re-run to update. Coexists with a kiosk browser on the same Pi. |
| **Wake the display on tap** | `MUSICFIG_ON_TAG_CMD` runs a command on its own thread whenever a tag lands, for example `gsd-screen on` to un-blank the room's wall panel. |
| **Dark house** | `gsd-pads off\|on\|status` blanks the pad's lights (and keeps them dark through tag events; figures still play) or gives the idle colour back, the way `gsd-screen off\|on` does the panel. `off` survives a service restart. Talks to the running service over localhost; see [`scripts/pi/README.md`](scripts/pi/README.md). |
| **Pad hot-plug** | The pad can be missing at boot or unplugged while running: one log line, quiet retries every 3 s, automatic reconnect, and the idle colour restored. No log spam, no crash. |
| **Headless-safe audio** | The audio device opens lazily and a missing sink (HDMI switched away, no speaker) never brings the service down. |
| **HomePod / AirPlay streaming** | `airplay:` tags stream a local file to a HomePod through [pyatv](https://pyatv.dev). Streaming runs on a background loop, so the pad keeps reading; lifting the figure stops the stream. |
| **Yoto card to HomePod** | `yoto_airplay: <card id>` streams a Yoto card (audiobooks, MYO uploads) to the room's HomePod. The Pi asks a small Yoto MCP service for the card's signed track URLs at tap time (one shared secret per household, never a Yoto token on the Pi) and pyatv streams them in order (Yoto serves AAC, so the Pi transcodes into one-minute MP3 segments with ffmpeg and plays them back to back). Lift the figure to stop. |
| **Yoto card on the Yoto itself** | `yoto: <card id>` plays the card on a real Yoto player ("card to device"): the Pi asks the same Yoto MCP to start it on `yoto_player` (a player id, its name, `"@room"` via `room_yoto_players`, or by default whichever player is online). Lift the figure to stop. No Yoto token on the Pi. |
| **Room-aware tags** | Each Pi knows its room (`MUSICFIG_ROOM`, default: hostname). A tag can carry per-room overrides and `homepod: "@room"` targets that room's speaker. |
| **Samsung TV, local API** | `samsungtv_host` + `samsungtv_mac` wake the TV (Wake-on-LAN, then KEY_POWER over the TV's own websocket) and clear its home bar before an Apple TV / Xbox tag; the Apple TV and the Xbox take the HDMI input themselves over HDMI-CEC. No SmartThings cloud, no token that expires after 24 h: one Allow prompt on the TV, the token stays in `/etc/musicfig`. |
| **Optional integrations** | Apple TV (Disney+, Netflix, YouTube deep links), HomePod, Hue Sync Box and Xbox are optional imports: a Pi without them still runs. `install.sh` installs the extras by default (`MUSICFIG_EXTRAS=no` to skip). |
| **Tests** | `python -m unittest` (see `tests/`). `MUSICFIG_NO_AUTOSTART=1` (set by `tests/__init__.py`) makes `import app` skip starting the pad thread; the service never sets it. |

## How a house looks

```
                 ┌──────────── each room ────────────┐
   figure ──tap──►  LEGO pad ──USB──► Raspberry Pi 5  │
                 │                    │  musicfig     │
                 │        ┌───────────┼────────────┐  │
                 │        ▼           ▼            ▼  │
                 │   wall panel   panel speaker   LAN │
                 │   (wake/blank)  (MP3, ALSA)      │  │
                 └──────────────────────────────────┼──┘
                                                    ▼
                          HomePod (AirPlay) · Apple TV (pyatv) · TV input switch
```

## Quick start on a Raspberry Pi

```bash
# on a fresh Raspberry Pi OS Lite (64-bit), as a user with sudo:
git clone https://github.com/butterflysilver/musicfig.git
cd musicfig
sudo bash scripts/pi/install.sh          # MUSICFIG_BRANCH=<branch> to pin a branch
sudo tail -f /var/lib/musicfig/musicfig.log
```

Put MP3s in `/var/lib/musicfig/music`, map tags in `/etc/musicfig/tags.yml`, tap a figure. The log prints the
UID of every new tag it sees. Full details, including the wall-display wake hook and how it coexists with a
kiosk, are in [`scripts/pi/README.md`](scripts/pi/README.md).

## Configuration examples (demo data)

All identifiers below are the upstream sample tags or made up; nothing here is a real household config.

```yaml
mp3_dir: /var/lib/musicfig/music
lights: on
# tag_debounce_seconds: 1.5   # a figure must be off the pad this long to count as lifted (0 = at once)

# Which HomePod belongs to which room (room = MUSICFIG_ROOM, i.e. the Pi's hostname).
room_homepods:
  living-room: Living Room HomePod
  playroom: Playroom HomePod

# Which Yoto player usually lives in which room, for `yoto_player: "@room"`.
# A room without an entry falls back to "@online" (the players are portable).
room_yoto_players:
  playroom: Playroom Yoto

# Samsung TV over its local API (optional). The TV's IP and Wi-Fi MAC; the
# token from the one-time pairing lives in samsungtv_token_file, never here.
samsungtv_host: 192.168.1.60
samsungtv_mac: "AA:BB:CC:DD:EE:FF"
# samsungtv_token_file: /etc/musicfig/samsungtv.token   # default
# samsungtv_name: musicfig playroom                     # default: musicfig <MUSICFIG_ROOM or hostname>
# samsungtv_wake_timeout: 12                            # seconds to wait for the TV to report on

identifier:
  05631b62124:
    name: Peter Pan
    playlist: peterpan            # a folder of MP3s under mp3_dir, played on the panel speaker
    shuffle: on

  04ec806a0b4080:
    name: Gramatik
    mp3: justjammin.mp3

  04aabbccddee80:                 # made-up UID
    name: Sleepy song (room aware)
    airplay: lullaby.mp3          # default: stream to this room's HomePod...
    homepod: "@room"
    rooms:
      kitchen:                    # ...except in the kitchen, which has no HomePod:
        airplay: null             # null drops an inherited key
        mp3: lullaby.mp3          # play on the panel speaker instead

  04ffeeddccbb81:                 # made-up UID
    name: Cinderella
    disney: https://www.disneyplus.com/movies/cinderella/VJPw3bEy9iHj   # launches on the Apple TV

  04112233445581:                 # made-up UID
    name: Creeper
    youtube: https://www.youtube.com/watch?v=dQw4w9WgXcQ   # any watch / youtu.be link or a bare video id

  04112233445582:                 # made-up UID
    name: Toy Story (Apple TV app)
    appletv_url: https://tv.apple.com/us/movie/toy-story/umc.cmc.3l8b0kd7u1fd3y8b2fdxzg0ja   # passed to tvOS untouched

  04aabbccdd0081:                 # made-up UID
    name: Goodnight Moon (on the Yoto)
    yoto: abc12                   # a card id from the Yoto library, played on the Yoto player
    yoto_player: "@room"          # or a player name / id; omit for "whichever is online"
```

Notes:

* HomePods stream without pairing when the Home app's *Allow Speaker & TV Access* is set to *Everyone* (or
  *Anyone on the Same Network*). Apple TVs need a one-time PIN pairing (Companion protocol; put the result in
  `appletv_name` / `appletv_id` / `appletv_companion_credentials`); see the pyatv docs. The first app launch
  from a new device shows an "Open in ...?" prompt on the TV that must be confirmed with the real remote once;
  tvOS remembers it. YouTube links are sent as `youtube://www.youtube.com/watch?v=<id>` because tvOS refuses
  plain https links. Two optional top-level keys for the `youtube:` action: `appletv_cec_wake: true` sleeps and
  wakes the Apple TV before the launch so the TV turns on / switches to its input over HDMI-CEC (adds ~8 s);
  `youtube_ok_delay: 4` presses Select on the Apple TV that many seconds after the launch (YouTube's account
  chooser picks its first account). `appletv_url: <anything tvOS will open>` is the generic form (Apple TV app
  movies, other apps' URL schemes, Deeplink-app bookmarks) with the same `appletv_cec_wake` and its own
  `appletv_url_ok_delay` / `appletv_url_ok_key`: one key or a sequence; the delay is one gap for every key or
  a list (`12, 5`: first key 12 s after the launch, the next 5 s later). An Apple TV HD needs ~12 s after a
  cold wake before the chooser is up, a 4K ~7 s. The Apple TV
  app on a multi-account box shows "Who's watching?" first and then waits on the title page, so
  `appletv_url_ok_key: select, play_pause` with `appletv_url_ok_delay: 3` picks the highlighted account and
  starts playback (the Deeplink developer's own Shortcut does open, wait, Play/Pause). Lifting the figure
  that started a video presses Play/Pause again (lift-to-pause; it is a toggle, so a video paused by hand
  resumes on lift - Apple has no pause-only command). Putting the SAME figure back after a lift just resumes
  (one Play/Pause): no relaunch, no sleep/wake, no chooser keys - tvOS resumes a title by itself on relaunch
  and the cold-start keys would pause it again. A different figure does a WARM launch when a TV action ran in the last
  `appletv_warm_minutes` (10): no sleep/wake, no chooser keys, just Play `appletv_url_warm_delay` (4) s after the
  title opens - so swapping figures is quick (set `appletv_ip`: without it every power check below is a 5 s scan).
  Both shortcuts first ask the box for its real power state, and a full cold start is done instead when it is not
  awake or not reachable - normally the case after someone turned the TV off with the remote inside the window
  (HDMI-CEC puts the Apple TV to sleep with the TV; with CEC off it stays awake and the shortcut is still taken).
  The first tap after a quiet spell does the full cold start. The Pi reconnects to the Apple TV around the sleep/wake and retries a failed launch
  once on a fresh session (tvOS answers "Open URL failed" on a session that slept); set `appletv_ip` to make
  those reconnects near-instant.
* `deeplink: <url or scheme>` goes through the **Deeplink** tvOS app (celerityapps, TestFlight) instead: with
  `deeplink_server: http://<apple-tv-ip>` at the top level the Pi calls its web server (`GET /open?target=...`),
  which opens things pyatv's Companion launch cannot (Pluto `plutotv://live-tv/<slug>`, `vlc-x-callback://`,
  raw `.m3u8` streams in the app's own player, Apple TV app movie pages). tvOS suspends the app - and its
  server - whenever another app is in front, so a refused connection is normal: the Pi opens the DeepLink app
  over pyatv (`deeplink_app_id`, default `com.celerity.DeepLink`), waits ~2.5 s and asks again; only if it
  still does not answer is the same target handed to pyatv and the fallback logged (after an Apple TV reboot
  the server may need a force-quit/reopen of the app on the TV). On a cold start the Pi sleeps/wakes the box over
  pyatv before asking the server, so HDMI-CEC switches the TV input whichever path opens the target. YouTube links
  still want the `youtube://` form. A value
  without a scheme (`deeplink: Toy Story`) is the display name of a deep link saved in the app (`/open?name=`),
  so a link validated on the phone first can be reused by name. API: https://celerityapps.com/deeplinks/docs.
  `deeplink_server` can be the Apple TV's `.local` name (`http://Living-Room.local`) or its IP. Purchased Apple
  TV app movies: share the title in the TV app and use the full `https://tv.apple.com/us/movie/...` link.
* A room with no entry in `room_homepods` makes `"@room"` resolve to nothing, so the tag falls back to its
  other actions rather than playing on the wrong speaker.
* `tag_debounce_seconds` (top level, default `1.5`): how long a figure must be off the pad before it counts as
  lifted. A tag that sits badly on the pad (a thin NFC sticker more than a LEGO figure) is reported as taken
  off and put back again and again; without the wait every blip paused the film and then resumed or relaunched
  it. A tag that is back within the wait - on any pad - never left as far as musicfig is concerned: nothing is
  paused, restarted or re-run, and the log gets one `flap suppressed` line per tag per minute. The price is
  that really lifting a figure now takes up to that long (1.5 s) to pause or stop what it started. Allowed
  range 0 to 10; `0` turns the wait off (every lift acts at once, the old behaviour). No restart is needed: a
  changed value is picked up the next time a figure is really placed on the pad (that is when `tags.yml` is
  re-read), not by a lift or a flap.
* A Samsung TV is driven over its **local** API (`samsungtv_host`, the TV's IP; `samsungtv_mac`, its Wi-Fi
  MAC): `GET :8001/api/v2/` reports the power state with no auth, remote keys go over the `:8002` websocket
  (`samsungtvws`), and a TV in standby is woken with a Wake-on-LAN magic packet followed by KEY_POWER once it
  answers (the TV setting *Power On with Mobile* must be on; it reports on ~3 s later, `samsungtv_wake_timeout`
  caps the wait at 12 s). Before an Apple TV or Xbox tag the pad only makes sure the TV is on and presses
  KEY_EXIT to clear Samsung's home bar (`ensure_on()`); the **input is not chosen by the pad** - the Apple TV
  (`appletv_cec_wake`) and the Xbox take it themselves over HDMI-CEC. The local API never says which input is
  live and this set ignores the numbered KEY_HDMI1-4, so `get_current_input()` is always `None` and
  `set_input_source()` is a logged no-op. The old SmartThings cloud keys (`smartthings_token`,
  `smartthings_tv_device_id`, `smartthings_appletv_input`) are gone: left in `tags.yml` without
  `samsungtv_host` they log one warning and the TV counts as unconfigured. Pairing is a one-time step per Pi
  (see *Security and privacy*).
* Xbox input switching relies on the console, not the pad: on the Xbox, *Settings > General > TV & display
  options > Device control* must have HDMI-CEC on with "console turns on the TV" and "console switches the
  TV input" (or equivalent) ticked, and the power mode must be *Sleep* with remote features enabled, or the
  Xbox Live wake-up is "not delivered" and nothing switches. The pad just wakes the TV first so the
  console's CEC request lands on a TV that is listening.

## Security and privacy

* The Yoto shared secret lives in `/etc/musicfig/yoto-tracks.key` (root-owned, readable by the service user only). Copy it with `scp`; it is never in the repo or the unit file.
* The Samsung TV's remote token lives in `/etc/musicfig/samsungtv.token` (owner `musicfig`, mode 0600; never in
  `tags.yml`, never logged). It is minted by the TV during a one-time pairing, run on the Pi after the install
  and after `samsungtv_host` / `samsungtv_mac` are in `tags.yml`:

  ```bash
  sudo MUSICFIG_NO_AUTOSTART=1 MUSICFIG_LOG_FILE=/dev/null PYTHONPATH=/etc/musicfig:/opt/musicfig /opt/musicfig/.venv/bin/python -m app.samsungtv pair --host <tv ip> --mac <tv mac>     # press Allow on the TV (30 s)
  sudo chown musicfig:musicfig /etc/musicfig/samsungtv.token && sudo chmod 0600 /etc/musicfig/samsungtv.token
  sudo MUSICFIG_NO_AUTOSTART=1 MUSICFIG_LOG_FILE=/dev/null PYTHONPATH=/etc/musicfig:/opt/musicfig /opt/musicfig/.venv/bin/python -m app.samsungtv status --host <tv ip>                  # PowerState / name / model
  ```

  `MUSICFIG_NO_AUTOSTART=1` keeps the command from starting a second pad thread next to the service,
  `MUSICFIG_LOG_FILE=/dev/null` keeps it from dropping a root-owned `musicfig.log` in the current directory, and
  `/opt/musicfig` on `PYTHONPATH` is what lets `-m app.samsungtv` find the package from any directory. The TV
  lists the pad as `musicfig <room>` (`samsungtv_name`) under *Connection > External Device Manager > Device
  Connection Manager*, where the pairing can be revoked; the token file is then deleted and the pairing redone.
  A pairing done on one Pi does not carry to another: each Pi pairs once with the TV in its room.
* `tags.yml` and `config.py` are **git-ignored on purpose**: they hold pairing credentials and API tokens.
  Never commit them, never paste them into an issue. Copy them to a Pi with `scp`.
* The service runs as an unprivileged system user; the pad is the only USB device it can open (udev rule).
* Nothing listens on the internet. The web UI binds to localhost; AirPlay and Apple TV traffic stays on the LAN.
  The two outbound reports (`scripts/report_pad.py`, the Figures page; `scripts/report_network.py`, the Network
  page) send figure names, actions and titles, and the pad's Wi-Fi link plus the MACs and IPs it sees on its LAN,
  only: every secret-looking key is stripped first and the scripts refuse to send a payload that still holds one.
* The examples in this README are demo data. Real device names, addresses and identifiers live only in the
  private config.

## How this was built

This fork is a working example of "AI pair-built" home automation:

1. Each change starts as a spec in an issue tracker, is implemented on a branch by Claude Code, and goes
   through a hostile self-review pass (a stop hook that asks for a senior-dev critique before finishing).
2. Everything is verified on the actual hardware before it counts as done: pads unplugged mid-play,
   Pis rebooted headless, HomePods listened to.
3. Bugs found that way became fixes here: an unquoted systemd `Environment=` that split on spaces, a JACK
   segfault when the HDMI sink vanished, a libusb device list that never sees a pad re-appear after a sysfs
   rebind, and a pad that was simply faulty.

Contributions welcome. The upstream project appears unmaintained; generic fixes from here are offered
upstream as pull requests, and this fork is kept as the living version.

---

*Original project documentation follows.*

# Musicfig (upstream README)
<p/>
Make your LEGO Minifigures play music using a Raspberry Pi and a LEGO Dimensions toy pad.
<p align="center">
  <img src="https://cdn-images-1.medium.com/max/800/1*v3m7mg7Y_Vzy2y8O8gKXMQ.jpeg" alt="Musicfig rig"/>
</p>
<p/>
Leveraging the NFC chip in a LEGO Dimensions tag, Minifigues can be assigned songs and cue music like a jukebox.
<p/>
Jukebox control is not limited to LEGO minifigures. Disney Infinity characters, Amiibos, Skylanders, NFC tags, stickers or cards can become a Musicfig.
<p/>
During song play, the LEGO Dimensions pad will light up for the duration of the song.
<p/>
For Spotify users, the album art of the currently playing track is displayed on your local Musicfig app site, as demonstrated on the 
<a href="https://nowplaying.musicfig.com?github">https://nowplaying.musicfig.com</a> site: <p/>
<p align="center">
  <!--- 
  Github will by default use it's Camo CDN to cache images (https://github.blog/2014-01-28-proxying-user-images/). 
  To override this, on the origin web server add the header Cache-Control no-cache. Also if you are using 
  Cloudflare set the Browser Cache TTL to respect existing headers. The nowplaying.png image is a Puppeteer 
  screenshot and updated every 5 minutes displaying what Meltaxa is actually listening to on the Musicfig.
  --->
  <img src="https://musicfig.com/images/nowplaying.png?github" alt="Musicfig now playing" width=60%/><br>
Musicfig's now playing page.
</p>

# You will require

| Hardware | NFC tags |
| --- | --- |
| <img src="https://cdn-images-1.medium.com/max/400/1*CAcSKjlKsD9Ld-iuKsCY-Q.jpeg"><br><ul><li>Raspberry Pi with Python 3.8 installed.</li><li>LEGO Dimensions pad from either a PS3, PS4 or Wii game console. The Xbox version is not supported.</li></ul>| <img src="https://cdn-images-1.medium.com/max/400/1*UtAav5Iu2iOGxoS7a1nzTg.png"><br>From Lego Dimensions character discs, Disney Infinity character toys, NFC NTAG213 tags, stickers or cards. |

To play music you can use the following **options**:

* MP3 files;
* A Spotify Premium subscription account. For an enhanced experience, Spotify is recommended but not required.

# Feature list

* Support LEGO Dimensions toy pads for PlayStation and Wii.
* Pad lights: with `lights: on` (default) the pads glow green when idle and a
  lightshow plays during MP3 playback. With `lights: off` the pads stay dark and a
  pad only lights (in its action's colour) while a figure is on it - it goes dark
  again when the figure is lifted.
* Play MP3 files.
* Play Spotify music.
    * The Musicfig web application will show in real time the currently playing Spotify track's album art.
* Musicfig allows automatic offline mode, for only MP3 music playing.
* Removing an active tag during song play will pause the track. Adding it back will resume play.

# Install

* Complete installation instructions is available in the Medium article "[My LEGO Minifigures Play Spotify](https://medium.com/@mellican/my-lego-minifigures-play-spotify-dc397e83280e)".

# Quick Install (without Spotify)

This allows Musicfig to play in offline mode, by accessing local MP3 files. 

**Raspberry Pi OS Bookworm/Trixie (venv, system user, systemd, coexists with the GSD kiosk):**
use the maintained recipe in [`scripts/pi/README.md`](scripts/pi/README.md) instead of the steps below.

Firstly, connect your LEGO Dimensions toy pad to the Raspberry Pi via the USB port.

Now connect the speakers to the Raspberry Pi.

Follow these steps to install and config the Musicfig software:

* Install Python 3.8+.
* Clone this repository and run the install.sh script. Musicfig will start automatically.
* Copy your mp3 files to the music folder.
* Place your first tag on the pad and watch the console or musicfig.log as the app discovers the UID value.
* Edit the tags.yml file with the UID and the mp3 file to be played.
* Place the tag off and on again. 
* A track should now start playing locally.

# Using Docker

A Musicfig docker image is available from Docker hub. Before using the image, you will need to bootstrap
the Raspberry Pi to configure the LEGO usb device which the container will need access to:

```
curl -L https://raw.githubusercontent.com/meltaxa/musicfig/master/install.sh | bash -s -- --docker
```

The bootstrap script also downloads the example config.py and tags.yml files. Place these in a directory
of your choosing, say /home/pi/musicfig and update these files accordingly. See the complete install
instructions in the Medium article 
"[My LEGO Minifigures Play Spotify](https://medium.com/@mellican/my-lego-minifigures-play-spotify-dc397e83280e)" 
for Spotify configuration steps.

Next, find the USB bus and device mappings for the LEGO pad. Make sure it is plugged in. Look for Id "0e6f:0241":
```
lsusb | grep 0e6f:0241
```

Example output:
```
Bus 001 Device 008: ID 0e6f:0241 Logic3 
```

When running Docker, the device path will correspond to the bus and device numbers. For example, Bus 001 and Device 008 would correspond to: /dev/bus/usb/001/008.

Run Musicfig Docker example (change the config directory mount and usb device bus accordingly):
```
docker run -v /home/pi/musicfig:/config -p 5000:5000 --device=/dev/bus/usb/001/008 --device=/dev/snd meltaxa/musicfig
```
In this example, the /home/pi/musicfig is the directory where you store the config.py and tags.yml files.

# Stopping and Starting

To stop Musicfig:
```
sudo systemctl stop musicfig
```

To Start Musicfig:
```
sudo systemctl start musicfig
```

# Updating

* Re-run the install.sh script to pull down the latest code. 

# Everything is Awesome!
<p align="center">
  <img src="https://musicfig.com/images/1.jpg" width=80%>
</p>
Send feedback and photos of your Musicfigs and rigs over in the <a href="https://github.com/meltaxa/musicfig/discussions">Discussions</a>
section.
