#!/usr/bin/env python

from app import webhook
from mutagen.mp3 import MP3
import app.spotify as spotify
import app.appletv as appletv
import app.huesyncbox as huesyncbox
import app.samsungtv as samsungtv
import app.homepod as homepod
import app.xboxctl as xboxctl
import app.yoto_tracks as yoto_tracks
import app.tags as nfctags
import app.debounce as debounce
import binascii
import logging
import os
import socket
import shlex
import subprocess
import sys
import threading
import time
import random

# Windows: Load libusb before importing usb.core
if sys.platform == 'win32':
    import ctypes
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    libusb_path = os.path.join(base_dir, 'venv', 'Lib', 'site-packages', 'libusb', '_platform', 'windows', 'x86_64', 'libusb-1.0.dll')
    if os.path.exists(libusb_path):
        # os.environ['PYUSB_DEBUG'] = 'debug'  # Disabled - too verbose
        ctypes.CDLL(libusb_path)

import usb.core
import usb.util
import app.mp3player as mp3player
import glob

logger = logging.getLogger(__name__)

# Which room this pad is in (the Pi's hostname unless MUSICFIG_ROOM says
# otherwise); tags can behave differently per room, see tags.resolve_for_room.
ROOM = os.environ.get('MUSICFIG_ROOM') or socket.gethostname().split('.')[0]

# How often to look for a pad that is missing or was unplugged.
RECONNECT_INTERVAL = 3.0

# A pad that WAS working and has been gone this long makes the process exit
# so systemd (Restart=always) brings it back with a fresh libusb context:
# libusb's cached device list can miss a device that reappears without an
# add event (seen with a sysfs unbind/bind on the game-room Pi, 2026-09-18).
PAD_GONE_RESTART_AFTER = 60.0

# libusb errnos that mean the pad is gone or wedged (unplugged, port reset,
# hub dropped it, endpoint stalled): EIO, ENODEV, EPIPE. Anything else is
# treated as transient.
_PAD_GONE_ERRNOS = (5, 19, 32)

# The "a figure is playing" marker for the network watchdog (life-ops #121):
# scripts/pi/netwatch.sh puts its Wi-Fi bounce off while this file exists,
# because a local MP3 or a HomePod stream on the same mesh extender plays
# fine without the gateway and the bounce (and the reboot behind it) would
# cut it. systemd creates /run/musicfig for the service (RuntimeDirectory=)
# and removes it when musicfig stops, so a crash never leaves a stale marker.
# On a box without that directory the marker is simply not kept.
PLAYING_FILE = os.environ.get('MUSICFIG_PLAYING_FILE', '/run/musicfig/playing')
_playing_sources = set()
_playing_lock = threading.Lock()
_playing_warned = False


def set_playing(source, playing):
    """Record that `source` started or stopped playing: 'mp3' for the local
    player, ('homepod', <stream token>) per HomePod stream. The marker exists
    while at least one source is playing."""
    global _playing_warned
    with _playing_lock:
        before = bool(_playing_sources)
        (_playing_sources.add if playing else _playing_sources.discard)(source)
        after = bool(_playing_sources)
        if after == before:
            return
        try:
            if after:
                open(PLAYING_FILE, 'w').close()
            else:
                os.remove(PLAYING_FILE)
        except FileNotFoundError:
            if after and not _playing_warned:
                _playing_warned = True
                logger.info('no %s: the network watchdog will not see playback' % os.path.dirname(PLAYING_FILE))
        except OSError as e:
            logger.warning('playing marker %s: %s' % (PLAYING_FILE, e))


# A HomePod stream reports its own start and end (it can run out on its own
# with the figure still on the pad), keyed by its own token so a replaced
# stream's late end cannot clear the marker under the one that replaced it;
# the local player's states come through the monitor thread in Base.initMp3.
homepod.on_playing = lambda stream, playing: set_playing(('homepod', stream), playing)

# `gsd-pads off|on` (life-ops #75): the pad counterpart of `gsd-screen off`.
# While the flag is set no light command reaches the pad - the tag loop, the
# lightshow and the reconnect repaint all go through Dimensions.switch_pad /
# fade_pad / flash_pad - so the house stays dark through tag events (the
# music still plays); `on` clears it and the pad loop repaints the idle
# colour (Base.repaintPads). The service owns the USB pad, so the CLI
# (scripts/pi/pads.py, installed as gsd-pads) asks it over the localhost web
# port (app/pads.py). The flag persists as a file so a restart in the night
# (or the pad-gone exit above) does not light the pads again; where the file
# cannot be written the flag still holds until the service restarts.
PADS_OFF_FILE = os.environ.get('MUSICFIG_PADS_OFF_FILE', 'pads-off')
_pads_off = False
_pads_changed = threading.Event()  # set by set_pads_off, cleared by the pad loop
_pad_driver = None                 # the Dimensions the pad loop drives; None before startLego


def load_pads_off():
    """Pick the flag up from the file (service start)."""
    global _pads_off
    _pads_off = os.path.exists(PADS_OFF_FILE)
    if _pads_off:
        # The pad lights itself up at power-on, so the first pass of the pad
        # loop must paint it dark (repaintPads), not just hold the idle paint.
        _pads_changed.set()
        logger.info('gsd-pads off is in force: lights stay dark until `gsd-pads on`')
    return _pads_off


def pads_off():
    return _pads_off


def set_pads_off(off):
    """Record `gsd-pads off` (True) or `on` (False) and ask the pad loop to
    repaint. Returns the state now in force."""
    global _pads_off
    _pads_off = bool(off)
    try:
        if _pads_off:
            open(PADS_OFF_FILE, 'w').close()
        elif os.path.exists(PADS_OFF_FILE):
            os.remove(PADS_OFF_FILE)
    except OSError as e:
        logger.warning('pads-off marker %s: %s' % (PADS_OFF_FILE, e))
    _pads_changed.set()
    logger.info('gsd-pads %s' % ('off: lights stay dark until `gsd-pads on`' if _pads_off
                                 else 'on: idle colour restored'))
    return _pads_off


def pad_count():
    """Pads attached right now: 1 while the USB pad is open, else 0."""
    driver = _pad_driver
    return 1 if driver is not None and driver.dev is not None else 0


def pads_status():
    return {'off': _pads_off, 'pads': pad_count()}


load_pads_off()


class Dimensions():
    """The LEGO Dimensions pad. Survives the pad being absent at start-up
    or unplugged while running: every call is a no-op until reconnect()
    brings it back, and nothing here spins or raises."""

    def __init__(self):
        self.dev = None
        self._retry_at = 0.0
        self._last_error = None  # last failure logged, so repeats stay quiet
        self._gone_since = None  # set when a working pad disappears
        self.pad_colours = {}    # pad -> the colour last painted on it (switch_pad)
        self.reconnect()

    def reconnect(self):
        """(Re)open the pad if it is not open. Returns True only at the
        moment a pad comes online so the caller can restore its lights.
        Attempts are spaced RECONNECT_INTERVAL apart and the wait is
        slept here, so a missing pad costs no CPU."""
        if self.dev is not None:
            return False
        now = time.monotonic()
        if now < self._retry_at:
            time.sleep(min(self._retry_at - now, 0.5))
            return False
        self._retry_at = now + RECONNECT_INTERVAL
        try:
            self.dev = self.init_usb()
        except (ValueError, usb.core.USBError) as e:
            self.dev = None
            if str(e) != self._last_error:
                logger.warning('LEGO pad not available (%s); retrying every %ss'
                               % (e, RECONNECT_INTERVAL))
                self._last_error = str(e)
            if self._gone_since is not None                     and now - self._gone_since > PAD_GONE_RESTART_AFTER:
                logger.error('LEGO pad gone for %.0fs; exiting so systemd restarts '
                             'musicfig with a fresh USB view' % (now - self._gone_since))
                logging.shutdown()
                os._exit(3)  # startLego may run off the main thread; be certain
            return False
        self._last_error = None
        self._gone_since = None
        logger.info('LEGO pad connected')
        return True

    def _lost(self, err):
        """Forget a pad that stopped answering; reconnect() takes it from here."""
        logger.warning('LEGO pad lost (%s); waiting for it to come back' % err)
        try:
            usb.util.dispose_resources(self.dev)
        except Exception:
            pass
        self.dev = None
        self._gone_since = time.monotonic()
        self._retry_at = self._gone_since + RECONNECT_INTERVAL

    @staticmethod
    def _is_gone(err):
        return (getattr(err, 'errno', None) in _PAD_GONE_ERRNOS
                or 'No such device' in str(err))

    def init_usb(self):
        dev = usb.core.find(idVendor=0x0e6f, idProduct=0x0241)

        if dev is None:
            raise ValueError('pad not found on USB')

        # Windows with WinUSB doesn't need kernel driver detach
        try:
            if dev.is_kernel_driver_active(0):
                dev.detach_kernel_driver(0)
        except NotImplementedError:
            pass  # Windows doesn't support this

        # Initialise portal
        dev.set_configuration()

        # Claim the interface explicitly (needed for WinUSB)
        usb.util.claim_interface(dev, 0)
        logger.info('USB interface claimed')

        dev.write(1,[0x55, 0x0f, 0xb0, 0x01, 0x28, 0x63, 0x29, 0x20, 0x4c,
                     0x45, 0x47, 0x4f, 0x20, 0x32, 0x30, 0x31, 0x34, 0xf7,
                     0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
                     0x00, 0x00, 0x00, 0x00, 0x00])
        return dev

    def send_command(self, command):
        checksum = 0
        for word in command:
            checksum = checksum + word
            if checksum >= 256:
                checksum -= 256

        message = command + [checksum]

        while len(message) < 32:
            message.append(0x00)

        dev = self.dev  # snapshot: the main loop may drop it from another thread
        if dev is None:
            return
        try:
            dev.write(1, message)
        except usb.core.USBError as e:
            if self._is_gone(e):
                self._lost(e)
            else:
                logger.warning('USB write error: %s' % e)

    # The three light commands are the only way a pad lights, so `gsd-pads
    # off` is enforced here: while the flag is set only a dark paint goes
    # through (that is how `off` itself blanks the pads), fades and flashes
    # are dropped.
    def switch_pad(self, pad, colour):
        if _pads_off and any(colour):
            return
        # Remembered so a tag that flaps from one pad to another can take its
        # colour along (Base.tagFlapped). Pad 0 is all three pads.
        for p in ((1, 2, 3) if pad == 0 else (pad,)):
            self.pad_colours[p] = colour
        self.send_command([0x55, 0x06, 0xc0, 0x02, pad, colour[0],
                          colour[1], colour[2],])
        return

    def fade_pad(self, pad, pulse_time, pulse_count, colour):
        if _pads_off:
            return
        self.send_command([0x55, 0x08, 0xc2, 0x0f, pad, pulse_time,
                          pulse_count, colour[0], colour[1], colour[2],])
        return

    def flash_pad(self, pad, on_length, off_length, pulse_count, colour):
        if _pads_off:
            return
        self.send_command([0x55, 0x09, 0xc3, 0x03, pad,
                          on_length, off_length, pulse_count,
                          colour[0], colour[1], colour[2],])
        return

    def update_nfc(self):
        dev = self.dev
        if dev is None:
            return
        try:
            inwards_packet = dev.read(0x81, 32, timeout = 100)
            bytelist = list(inwards_packet)
            if not bytelist:
                return
            # Only log NFC events, not every USB packet
            if bytelist[0] == 0x56:
                pad_num = bytelist[2]
                uid_bytes = bytelist[6:13]
                identifier = binascii.hexlify(bytearray(uid_bytes)).decode("utf-8")
                identifier = identifier.replace('000000','')
                removed = bool(bytelist[5])
                if removed:
                    response = 'removed:%s:%s' % (pad_num, identifier)
                else:
                    response = 'added:%s:%s' % (pad_num, identifier)
                return response
        except usb.core.USBTimeoutError:
            # Normal timeout, no data available
            return
        except usb.core.USBError as e:
            if self._is_gone(e):
                self._lost(e)
            else:
                logger.warning('USB error: %s' % e)
                time.sleep(0.1)  # never spin on a repeating error
            return
        except Exception as e:
            logger.warning('NFC read error: %s' % e)
            time.sleep(0.1)
            return

def run_tag_hook(cmd, identifier, pad, timeout=30):
    """Run MUSICFIG_ON_TAG_CMD in the background and log its outcome.

    The command is a shell string from the unit's environment (operator
    controlled, not tag controlled). It is waited on with a timeout so the
    child is reaped and a hung hook cannot pile up.
    """
    def worker():
        try:
            result = subprocess.run(cmd, shell=True, timeout=timeout,
                                    stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE)
            if result.returncode == 0:
                logger.info('tag %s on pad %s: on-tag hook ok' % (identifier, pad))
            else:
                err = result.stderr.decode('utf-8', 'replace').strip().splitlines()
                logger.warning('on-tag hook exited %s: %s' % (
                    result.returncode, err[-1] if err else '(no output)'))
        except subprocess.TimeoutExpired:
            logger.warning('on-tag hook timed out after %ss' % timeout)
        except OSError as e:
            logger.warning('on-tag hook failed to start: %s' % e)
    threading.Thread(target=worker, name='on-tag-hook', daemon=True).start()


class Base():
    def __init__(self):
        self.OFF = [0, 0, 0]
        self.RED = [255, 0, 0]
        self.GREEN = [0, 255, 0]
        self.BLUE = [0, 0, 255]
        self.PINK = [255, 192, 203]
        self.ORANGE = [255, 165, 0]
        self.PURPLE = [255, 0, 255]
        self.LBLUE = [173, 216, 230]  # Light blue (was incorrectly white)
        self.OLIVE = [128, 128, 0]
        # Use list of actual colors instead of strings for eval()
        self.COLOURS = [
            self.RED, self.GREEN, self.BLUE, self.PINK,
            self.ORANGE, self.PURPLE, self.LBLUE, self.OLIVE
        ]
        self.base = self.startLego()

    def randomLightshow(self,duration = 60):
        logger.info("Lightshow started for %s seconds." % duration)
        self.lightshowThread = threading.currentThread()
        t = time.perf_counter()
        while getattr(self.lightshowThread, "do_run", True) and (time.perf_counter() - t) < duration:
            pad = random.randint(0,2)
            self.colour = random.randint(0, len(self.COLOURS) - 1)
            self.base.switch_pad(pad, self.COLOURS[self.colour])
            time.sleep(round(random.uniform(0,0.5), 1))
        self.base.switch_pad(0,self.OFF)

    def startLightshow(self,duration_ms):
        if switch_lights:
            self.lightshowThread = threading.Thread(target=self.randomLightshow,
                args=([(duration_ms / 1000)]))
            self.lightshowThread.daemon = True
            self.lightshowThread.start()

    def initMp3(self):
        self.p = mp3player.Player()

        def monitor():
            global mp3state
            global mp3elapsed
            # Daemon thread - runs forever monitoring player state
            while True:
                state = self.p.event_queue.get(block=True, timeout=None)
                mp3state = str(state[0]).replace('PlayerState.', '')
                mp3elapsed = state[1]
                set_playing('mp3', mp3state == 'PLAYING')

        monitor_thread = threading.Thread(target=monitor, name="monitor", daemon=True)
        monitor_thread.start() 

    def startMp3(self, filename, mp3_dir, is_playlist=False):
        global mp3_duration
        # load an mp3 file
        if not is_playlist:
            mp3file = mp3_dir + filename
            logger.info('Playing %s.' % filename)
            self.p.open(mp3file)
            self.p.play()

            audio = MP3(mp3file)
            mp3_duration = audio.info.length
            self.startLightshow(mp3_duration * 1000)
        else:
            self.p.playlist(filename)
            mp3_duration = 0
            if filename:
                for file_mp3 in filename:
                    audio = MP3(file_mp3)
                    mp3_duration = mp3_duration + audio.info.length
            else:
                logger.info('Check the folder, maybe empty!!!')
            self.startLightshow(mp3_duration * 1000)

    def stopMp3(self):
        global mp3state
        mp3state = 'STOPPED'

    def pauseMp3(self):
        global mp3state
        if mp3state == 'PLAYING':
            self.p.pause()
            logger.info('Track paused.')
            mp3state = 'PAUSED'
            return

    def playMp3(self, filename, mp3_dir):
        global t
        global mp3state
        spotify.pause()
        if previous_tag == current_tag and mp3state == 'PAUSED':
            # Resume
            logger.info("Resuming mp3 track.")
            self.p.play()
            remaining = mp3_duration - mp3elapsed
            if remaining >= 0.1:
                self.startLightshow(remaining * 1000)
                return
        # New play 
        self.stopMp3()
        self.startMp3(filename, mp3_dir)
        mp3state = 'PLAYING'

    def playPlaylist(self, playlist_filename, mp3_dir, shuffle=False):
        global mp3state
        list_mp3_to_play = []
        spotify.pause()

        mp3list = mp3_dir +'/'+ playlist_filename + '/*.mp3'
        ##logger.debug(mp3list)

        list_mp3_to_play = glob.glob(mp3list)

        if not list_mp3_to_play:
            logger.warning('Playlist folder "%s" is empty - no MP3 files found' % playlist_filename)
            self.base.flash_pad(pad=0, on_length=10, off_length=10,
                               pulse_count=3, colour=self.ORANGE)
            return

        if shuffle:
            random.shuffle(list_mp3_to_play)
        ##logger.debug(list_mp3_to_play)

        self.startMp3(list_mp3_to_play, mp3_dir, True)
        mp3state = 'PLAYING'

    def stopYoto(self, wait=False):
        """Stop the Yoto player this pad last started. Nothing to do if no
        `yoto:` tag is playing.

        A lift (wait=False) runs the stop on its own thread so a slow or
        unreachable MCP never stalls the pad loop - the lift must feel instant.
        A placement (wait=True: a figure was just put down) blocks until every
        stop has been sent - this one and any lift's still in flight - so no
        stop can race the new figure's play command and land after it,
        silencing the card that was just started."""
        pending = getattr(self, 'yoto_stop_thread', None)
        if wait and pending is not None and pending.is_alive():
            pending.join()
        player = getattr(self, 'yoto_player', None)
        if not player:
            return
        self.yoto_player = None
        reason = 'figure replaced' if wait else 'figure lifted'

        def worker():
            if yoto_tracks.player_command(player, 'stop'):
                logger.info('Yoto player stopped (%s)' % reason)
        if wait:
            worker()
        else:
            self.yoto_stop_thread = threading.Thread(target=worker, name='yoto-stop', daemon=True)
            self.yoto_stop_thread.start()

    def pauseAppleTv(self):
        """Lift-to-pause for the TV actions (youtube / appletv_url / deeplink):
        if this pad's current figure started video on the Apple TV, press
        Play/Pause. Runs on its own thread so a slow Companion session never
        stalls the pad loop (same shape as stopYoto)."""
        if not getattr(self, 'appletv_video', False):
            return
        self.appletv_video = False
        self.appletv_paused_url = None
        url = getattr(self, 'appletv_url_playing', None)

        def worker():
            # Only a lift press that really went through makes the figure
            # resumable; otherwise the next placement does a proper launch.
            if appletv.pause():
                self.appletv_paused_url = url
                self.appletv_paused_at = time.time()
                logger.info('Apple TV paused (figure lifted)')
        self.appletv_pause_thread = threading.Thread(target=worker, name='appletv-pause', daemon=True)
        self.appletv_pause_thread.start()

    def waitAppleTvPause(self):
        """A placement waits (bounded) for a lift's pause press still in
        flight, so the two never share the pyatv connection and the pause
        cannot land after the new title opened (it would act as Play)."""
        t = getattr(self, 'appletv_pause_thread', None)
        if t is not None and t.is_alive():
            t.join(12)

    def appleTvLaunchArgs(self, tags):
        """cec_wake / ok_delay / ok_key for a TV launch. Cold (no TV launch in
        the last `appletv_warm_minutes`, default 10): sleep/wake for HDMI-CEC,
        then the configured keys (Select for the account chooser, Play).
        Warm (a figure was swapped for another): the TV is on and the app is
        up, so no sleep/wake and no chooser - just Play after
        `appletv_url_warm_delay` seconds (default 4). The warm window is
        only a hint: if someone turned the TV off with the remote meanwhile
        the box reports asleep, and a Play on a sleeping box shows nothing -
        so the box's real power state is checked and a cold launch is done
        when it is not awake (or not reachable)."""
        if self.appleTvWarmAndAwake(tags):
            logger.info('Apple TV warm: no sleep/wake, Play only')
            warm_delay = tags.get('appletv_url_warm_delay', 4)
            return dict(cec_wake=False, ok_delay=4 if warm_delay is None else warm_delay, ok_key='play_pause')
        return dict(cec_wake=bool(tags.get('appletv_cec_wake', False)),
                    ok_delay=tags.get('appletv_url_ok_delay', 0) or 0,
                    ok_key=tags.get('appletv_url_ok_key', 'select') or 'select')

    def appleTvWarmSeconds(self, tags):
        try:
            return float(tags.get('appletv_warm_minutes', 10) or 0) * 60
        except (TypeError, ValueError):
            return 600

    def appleTvIsWarm(self, tags):
        """A TV launch (or resume) happened within appletv_warm_minutes."""
        last = getattr(self, 'appletv_last_launch', 0)
        return bool(last) and time.time() - last < self.appleTvWarmSeconds(tags)

    APPLETV_POWER_MEMO = 5  # seconds one placement may reuse the answer

    def appleTvAwake(self):
        """The box's real power state, asked at most once per placement: the
        resume check and the launch-args check happen back to back and each
        is_on_sync() is its own connect (a 5 s multicast scan on a room
        without appletv_ip)."""
        at, awake = getattr(self, 'appletv_power_memo', (0, False))
        if time.time() - at < self.APPLETV_POWER_MEMO:
            return awake
        awake = appletv.is_on_sync()
        self.appletv_power_memo = (time.time(), awake)
        return awake

    def appleTvWarmAndAwake(self, tags):
        """Warm window AND the box reports awake - the only case the
        sleep/wake (HDMI-CEC input switch) may be skipped."""
        if not self.appleTvIsWarm(tags):
            return False
        if self.appleTvAwake():
            return True
        logger.info('Apple TV within the warm window but not awake; doing a cold launch')
        return False

    def appleTvLaunched(self, url):
        """Bookkeeping after a successful launch: this is what is playing,
        nothing is paused any more."""
        self.appletv_video = True
        self.appletv_url_playing = url
        self.appletv_last_launch = time.time()
        self.appletv_paused_url = None
        self.appletv_power_memo = (time.time(), True)  # it just took a launch: awake

    def resumeAppleTvIfSame(self, url, pad, tags):
        """The same figure put back after a lift-to-pause: one Play/Pause
        resumes the video that is still up. No relaunch, no sleep/wake, no
        account-chooser keys - those are for a cold start and would pause a
        title that tvOS resumed by itself on relaunch. True when handled."""
        self.waitAppleTvPause()
        paused = getattr(self, 'appletv_paused_url', None)
        if not url or url != paused:
            return False
        # Only within the warm window: after that the box may be asleep or on
        # another input and a lone Play/Pause would do nothing visible.
        if time.time() - getattr(self, 'appletv_paused_at', 0) > self.appleTvWarmSeconds(tags):
            self.appletv_paused_url = None
            return False
        if not self.appleTvAwake():
            self.appletv_paused_url = None
            logger.info('Apple TV: same figure replaced but the box is not awake; relaunching')
            return False
        self.appletv_paused_url = None
        logger.info('Apple TV: same figure replaced, resuming')
        if appletv.pause():  # toggle
            self.appleTvLaunched(url)
            self.base.switch_pad(pad, self.PURPLE)
            return True
        return False

    def switchHdmiToAppleTv(self, tags):
        """
        Switch HDMI input to Apple TV using available methods.
        Tries Hue Sync Box first, then Samsung SmartThings TV.

        Returns:
            True if HDMI was switched, False otherwise
        """
        hdmi_switched = False

        # Try Hue Sync Box first (load config before checking)
        huesyncbox.load_config(tags)
        if huesyncbox.configured():
            logger.info('Switching HDMI via Hue Sync Box...')
            hdmi_switched = huesyncbox.switch_to_appletv_sync()

        # Fall back to the Samsung TV (local API: wake it, clear its overlay)
        if not hdmi_switched:
            samsungtv.load_config(tags)
            if samsungtv.configured():
                logger.info('Readying the Samsung TV for the Apple TV (local API)...')
                hdmi_switched = samsungtv.switch_to_appletv()

        return hdmi_switched

    def repaintPads(self, idle_colour):
        """A `gsd-pads off|on` landed since the last pass of the pad loop:
        paint every pad dark, or give it back the idle colour. Runs on the
        pad loop's thread so the hook never writes to the USB pad itself."""
        if not _pads_changed.is_set():
            return
        _pads_changed.clear()
        self.base.switch_pad(0, self.OFF if _pads_off else idle_colour)

    def paintPadOnline(self, idle_colour):
        """A pad just came (back) online: give it its idle colour - or paint
        it dark while `gsd-pads off` is in force, because a freshly plugged
        (or rebooted) pad runs its own light show and would stay lit."""
        self.base.switch_pad(0, self.OFF if _pads_off else idle_colour)

    def tagDebounceSeconds(self, tags):
        """`tag_debounce_seconds` (top level of tags.yml, default 1.5, 0 =
        off): how long a `removed` is held before it counts as a lift."""
        return debounce.window_seconds(tags.get('tag_debounce_seconds'))

    def tagRemoved(self, identifier, pad, idle_colour):
        """A figure really left the pad (its `removed` outlived the debounce
        window, or the debounce is off)."""
        if identifier == current_tag:
            try:
                self.lightshowThread.do_run = False
                self.lightshowThread.join()
            except AttributeError:
                pass  # No lightshow thread running
            self.pauseMp3()
            homepod.stop()
            self.stopYoto()
            self.pauseAppleTv()
            if spotify.activated():
                spotify.pause()
        # The lifted figure's pad goes back to idle, whatever
        # colour its action gave it (after the lightshow, which
        # blanks the pads as it ends).
        self.base.switch_pad(pad, idle_colour)

    def tagFlapped(self, identifier, pad, flap, idle_colour):
        """A tag was reported removed and added again inside the debounce
        window: it never left, so nothing is paused, resumed or relaunched.
        Its pad kept the action's colour because the removal never took
        effect; only a tag that came back on ANOTHER pad needs a repaint.
        One log line per tag per minute, however long it flaps."""
        if flap.from_pad != pad:
            # No colour on record for the old pad: blue, "tap registered".
            colour = self.base.pad_colours.get(flap.from_pad, self.BLUE)
            self.base.switch_pad(flap.from_pad, idle_colour)
            self.base.switch_pad(pad, colour)
        if flap.log_count:
            logger.info('tag %s on pad %s: flap suppressed (reported removed and added again; '
                        '%s since the last line, see tag_debounce_seconds)'
                        % (identifier, pad, flap.log_count))

    def startLego(self):
        global current_tag
        global previous_tag
        global mp3state
        global p
        global switch_lights
        global _pad_driver
        current_tag = None
        previous_tag = None
        mp3state = None
        nfc = nfctags.Tags()
        nfc.load_tags()
        tags = nfctags.resolve_for_room(nfc.tags, ROOM)
        logger.info('Pad room: %s' % ROOM)
        self.base = Dimensions()
        _pad_driver = self.base  # for gsd-pads status (pad_count)
        logger.info("Lego Dimensions base activated.")
        self.initMp3()
        try:
            switch_lights = tags['lights']
        except KeyError:
            switch_lights = True
        logger.info('Lightshow is %s' % switch_lights) #("disabled", "enabled")[switch_lights])
        homepod.warm_up()  # discover AirPlay devices now, not on the first tap
        # `lights: true`  - pads glow green when idle, lightshow while music plays.
        # `lights: false` - pads stay dark; a pad only lights while a figure is
        #                   on it (the action's colour), and goes dark again when
        #                   the figure is lifted.
        idle_colour = self.GREEN if switch_lights else self.OFF
        self.paintPadOnline(idle_colour)
        # Flap debounce (app/debounce.py): a `removed` is held for
        # tag_debounce_seconds and dropped if the same tag is `added` again.
        flaps = debounce.TagDebouncer()
        while True:
            if self.base.reconnect():
                # A pad just came (back) online: give it its idle colour.
                self.paintPadOnline(idle_colour)
            self.repaintPads(idle_colour)
            # Held removals whose window has passed: real lifts. Checked on
            # every pass, because a lift is followed by no packets at all
            # (update_nfc then returns None on its 100 ms read timeout).
            for gone, gone_pad in flaps.due():
                self.tagRemoved(gone, gone_pad, idle_colour)
            tag = self.base.update_nfc()
            if tag:
                status = tag.split(':')[0]
                pad = int(tag.split(':')[1])
                identifier = tag.split(':')[2]
                if status == 'removed':
                    # Not a lift yet: held until the window has passed (the
                    # loop above), unless the debounce is off (0).
                    for gone, gone_pad in flaps.removed(identifier, pad, self.tagDebounceSeconds(tags)):
                        self.tagRemoved(gone, gone_pad, idle_colour)
                if status == 'added':
                    flap = flaps.added(identifier, pad)
                    if flap.flap:
                        # The same tag's removal was still held: it never
                        # left. No hook, no stop, no relaunch.
                        self.tagFlapped(identifier, pad, flap, idle_colour)
                        continue
                    # A real placement. Lifts still held (other tags) take
                    # effect first, as if their window had already passed.
                    for gone, gone_pad in flap.removals:
                        self.tagRemoved(gone, gone_pad, idle_colour)
                    if flap.removals:
                        # Such a lift's Apple TV pause runs on its own
                        # thread and starts this instant: let it land before
                        # anything below launches a title (not every action
                        # waits for it itself), or it would act on the new one.
                        self.waitAppleTvPause()
                    # Optional hook: any tag placed on the pad runs this
                    # command (e.g. wake the room's wall display) on its own
                    # thread, so a slow hook never delays the music and the
                    # child is always reaped (no zombies).
                    on_tag_cmd = os.environ.get('MUSICFIG_ON_TAG_CMD')
                    if on_tag_cmd:
                        run_tag_hook(on_tag_cmd, identifier, pad)
                    # Blue = "tap registered", in both lights modes; actions
                    # that have a colour of their own replace it below, and
                    # the lift restores the idle colour.
                    self.base.switch_pad(pad = pad, colour = self.BLUE)

                    # Reload the tags config file, resolved for this room.
                    # A changed file also invalidates the Apple TV settings
                    # cached from it (name / id / pairing credentials), so a
                    # pairing added while running is picked up on the next tap.
                    if nfc.load_tags() is not None:
                        appletv.reset_config()
                    tags = nfctags.resolve_for_room(nfc.tags, ROOM)
                    try:
                        mp3_dir = tags['mp3_dir'] + '/'
                    except KeyError:
                        mp3_dir = os.path.dirname(os.path.abspath(__file__)) + '/../music/'
                    ##logger.debug(mp3_dir)

                    # Stop any current songs and light shows (any new figure
                    # replaces what is playing, on the HomePod and on the Yoto
                    # alike - so a lifted Yoto figure never plays on after a
                    # second figure was added beside it). The Yoto stop waits:
                    # sent in the background it could overtake the play below.
                    try:
                        self.lightshowThread.do_run = False
                        self.lightshowThread.join()
                    except AttributeError:
                        pass  # No lightshow thread running
                    homepod.stop()
                    self.stopYoto(wait=True)

                    if (identifier in tags['identifier']):
                        if current_tag is None:
                            previous_tag = identifier
                        else:
                            previous_tag = current_tag
                        current_tag = identifier
                        # A tag has been matched
                        if ('playlist' in tags['identifier'][identifier]):
                            playlist = tags['identifier'][identifier]['playlist']
                            if ('shuffle' in tags['identifier'][identifier]):
                                shuffle = True
                            else:
                                shuffle = False
                            self.playPlaylist(playlist, mp3_dir, shuffle)
                        if ('mp3' in tags['identifier'][identifier]):
                            filename = tags['identifier'][identifier]['mp3']
                            self.playMp3(filename, mp3_dir)
                        if ('slack' in tags['identifier'][identifier]):
                            webhook.Requests.post(tags['slack_hook'],{'text': tags['identifier'][identifier]['slack']})
                        if ('command' in tags['identifier'][identifier]):
                            command = tags['identifier'][identifier]['command']
                            logger.info('Running command: %s' % command)
                            try:
                                # Use subprocess for safer command execution
                                # shell=True required for complex commands, but input is from trusted config
                                subprocess.run(command, shell=True, check=False, timeout=30)
                            except subprocess.TimeoutExpired:
                                logger.warning('Command timed out after 30s: %s' % command)
                            except Exception as e:
                                logger.error('Command execution failed: %s' % e)
                        if ('spotify' in tags['identifier'][identifier]) and spotify.activated():
                            if current_tag == previous_tag:
                                self.startLightshow(spotify.resume())
                                continue
                            try:
                                position_ms = int(tags['identifier'][identifier]['position_ms'])
                            except (KeyError, ValueError):
                                position_ms = 0
                            self.stopMp3()
                            duration_ms = spotify.spotcast(tags['identifier'][identifier]['spotify'],
                                                           position_ms)
                            if duration_ms > 0:
                                self.startLightshow(duration_ms)
                            else:
                                self.base.flash_pad(pad = pad, on_length = 10, off_length = 10,
                                                    pulse_count = 6, colour = self.RED)
                        if ('spotify' in tags['identifier'][identifier]) and not spotify.activated():
                            current_tag = previous_tag
                        # Disney+ / Apple TV deep link
                        if ('disney' in tags['identifier'][identifier]) and appletv.activated():
                            self.stopMp3()
                            appletv.load_config(tags)
                            self.switchHdmiToAppleTv(tags)
                            disney_url = tags['identifier'][identifier]['disney']
                            logger.info('Launching Disney+: %s' % disney_url)
                            if appletv.launch_disney(disney_url):
                                self.base.switch_pad(pad, self.PURPLE)
                                # Wait for Disney+ to load movie page, then press OK to play
                                time.sleep(4)
                                samsungtv.send_key("OK")
                            else:
                                self.base.flash_pad(pad=pad, on_length=10, off_length=10,
                                                   pulse_count=6, colour=self.RED)
                        # Netflix deep link
                        if ('netflix' in tags['identifier'][identifier]) and appletv.activated():
                            self.stopMp3()
                            appletv.load_config(tags)
                            self.switchHdmiToAppleTv(tags)
                            netflix_url = tags['identifier'][identifier]['netflix']
                            logger.info('Launching Netflix: %s' % netflix_url)
                            if appletv.launch_netflix(netflix_url):
                                self.base.switch_pad(pad, self.PURPLE)
                                # Wait for Netflix to load (profile selection + content load)
                                time.sleep(6)
                                # First OK might dismiss profile selection or start content
                                samsungtv.send_key("OK")
                                time.sleep(1)
                                # Second OK to start playing
                                samsungtv.send_key("OK")
                            else:
                                self.base.flash_pad(pad=pad, on_length=10, off_length=10,
                                                   pulse_count=6, colour=self.RED)
                        # YouTube deep link
                        if ('youtube' in tags['identifier'][identifier]) and appletv.activated():
                            self.stopMp3()
                            appletv.load_config(tags)
                            self.switchHdmiToAppleTv(tags)
                            youtube_url = tags['identifier'][identifier]['youtube']
                            logger.info('Launching YouTube: %s' % youtube_url)
                            # appletv_cec_wake: sleep/wake the Apple TV first so the
                            # TV switches to its input over HDMI-CEC (~8 s).
                            # youtube_ok_delay: seconds after the launch to press
                            # Select on the Apple TV (YouTube's account chooser).
                            ok_delay = tags.get('youtube_ok_delay', 0) or 0
                            if self.resumeAppleTvIfSame(youtube_url, pad, tags):
                                ok_delay = 1  # nothing more to press
                            elif appletv.launch_youtube(youtube_url,
                                                        cec_wake=bool(tags.get('appletv_cec_wake', False))
                                                        and not self.appleTvWarmAndAwake(tags),
                                                        ok_delay=ok_delay):
                                self.appleTvLaunched(youtube_url)
                                self.base.switch_pad(pad, self.PURPLE)
                                if not ok_delay:
                                    # Wait for YouTube to load, then press OK to play
                                    # (the Apple TV's own Select covers this when
                                    # youtube_ok_delay is set - never both)
                                    time.sleep(4)
                                    samsungtv.send_key("OK")
                            else:
                                self.base.flash_pad(pad=pad, on_length=10, off_length=10,
                                                   pulse_count=6, colour=self.RED)
                        # Any other Apple TV deep link / URL scheme, passed through untouched
                        # (Apple TV app movies, Deeplink app bookmarks, ...). Same optional
                        # appletv_cec_wake; appletv_url_ok_delay presses Select afterwards.
                        if ('appletv_url' in tags['identifier'][identifier]) and appletv.activated():
                            self.stopMp3()
                            appletv.load_config(tags)
                            self.switchHdmiToAppleTv(tags)
                            atv_url = tags['identifier'][identifier]['appletv_url']
                            if self.resumeAppleTvIfSame(atv_url, pad, tags):
                                pass
                            elif appletv.launch_url(atv_url, **self.appleTvLaunchArgs(tags)):
                                self.appleTvLaunched(atv_url)
                                self.base.switch_pad(pad, self.PURPLE)
                            else:
                                self.base.flash_pad(pad=pad, on_length=10, off_length=10,
                                                   pulse_count=6, colour=self.RED)
                        # Deeplink app on the Apple TV (GET /open?target=...), pyatv as fallback
                        if ('deeplink' in tags['identifier'][identifier]) and appletv.activated():
                            self.stopMp3()
                            appletv.load_config(tags)
                            self.switchHdmiToAppleTv(tags)
                            dl_target = tags['identifier'][identifier]['deeplink']
                            if self.resumeAppleTvIfSame(dl_target, pad, tags):
                                pass
                            elif appletv.launch_deeplink(dl_target, **self.appleTvLaunchArgs(tags)):
                                self.appleTvLaunched(dl_target)
                                self.base.switch_pad(pad, self.PURPLE)
                            else:
                                self.base.flash_pad(pad=pad, on_length=10, off_length=10,
                                                   pulse_count=6, colour=self.RED)
                        # HomePod / AirPlay streaming
                        if ('airplay' in tags['identifier'][identifier]):
                            self.stopMp3()
                            homepod.load_config(tags)
                            airplay_file = tags['identifier'][identifier]['airplay']
                            # Check for optional target HomePod
                            airplay_target = tags['identifier'][identifier].get('homepod', None)
                            logger.info('Streaming to HomePod: %s' % airplay_file)
                            if homepod.stream_file(airplay_file, airplay_target):
                                self.base.switch_pad(pad, self.LBLUE)  # Light blue for audio
                            else:
                                self.base.flash_pad(pad=pad, on_length=10, off_length=10,
                                                   pulse_count=6, colour=self.RED)
                        # Yoto card -> HomePod: signed track URLs from the Yoto MCP,
                        # streamed in order; lifting the tag stops it (homepod.stop()).
                        if ('yoto_airplay' in tags['identifier'][identifier]):
                            self.stopMp3()
                            homepod.load_config(tags)
                            card_id = tags['identifier'][identifier]['yoto_airplay']
                            airplay_target = tags['identifier'][identifier].get('homepod', None)
                            logger.info('Yoto card %s -> HomePod %s' % (card_id, airplay_target or 'default'))
                            urls = [u for _t, u in yoto_tracks.fetch_tracks(card_id)]
                            if urls and homepod.stream_urls(urls, airplay_target):
                                self.base.switch_pad(pad, self.LBLUE)
                            else:
                                self.base.flash_pad(pad=pad, on_length=10, off_length=10,
                                                   pulse_count=6, colour=self.RED)
                        # Xbox control - power on Xbox and switch TV input
                        if ('xbox' in tags['identifier'][identifier]):
                            self.stopMp3()
                            xboxctl.load_config(tags)
                            logger.info('Powering on Xbox...')
                            # The TV only has to be on and clear of Samsung's home
                            # bar: the console takes the input over HDMI-CEC when
                            # it wakes (its Device control setting, see README).
                            samsungtv.load_config(tags)
                            if samsungtv.configured():
                                if samsungtv.ensure_on():
                                    logger.info('TV on; Xbox takes the input over HDMI-CEC')
                                else:
                                    logger.warning('TV not on; Xbox may wake on a dark screen')
                            # Power on Xbox
                            if xboxctl.sync_power_on():
                                self.base.switch_pad(pad, self.OLIVE)  # Yellow-green for Xbox
                                # Launch specific app if provided
                                xbox_app = tags['identifier'][identifier].get('xbox_app', None)
                                if xbox_app:
                                    time.sleep(3)  # Wait for Xbox to wake
                                    logger.info('Launching Xbox app: %s' % xbox_app)
                                    xboxctl.sync_launch_app(xbox_app)
                            else:
                                self.base.flash_pad(pad=pad, on_length=10, off_length=10,
                                                   pulse_count=6, colour=self.RED)
                        # Yoto card -> the real Yoto player ("card to device"):
                        # the Yoto MCP starts the card on the player named by
                        # yoto_player (id, name, "@room" or, by default, whichever
                        # player is online). Lifting the figure stops it.
                        if ('yoto' in tags['identifier'][identifier]):
                            self.stopMp3()
                            card_id = tags['identifier'][identifier]['yoto']
                            player = tags['identifier'][identifier].get('yoto_player', None)
                            logger.info('Yoto card %s -> Yoto player %s' % (card_id, player or '@online'))
                            playing = yoto_tracks.play_card(card_id, player)
                            if playing:
                                self.yoto_player = playing['id']
                                self.base.switch_pad(pad, self.PINK)  # Pink for Yoto
                            else:
                                self.base.flash_pad(pad=pad, on_length=10, off_length=10,
                                                   pulse_count=6, colour=self.RED)
                    else:
                        # Unknown tag. Display UID.
                        logger.info('Discovered new tag: %s' % identifier)
                        self.base.switch_pad(pad, self.RED)
