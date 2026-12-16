"""Tag flap debounce (app/debounce.py and its wiring in Base.startLego).

A tag sitting badly on the pad is reported removed and added again, over and
over (game room, 2026-12-16: an NFC sticker relaunched its film every ~9 s).
A `removed` is now held for tag_debounce_seconds and dropped when the same
tag is `added` again; only a removal that outlives the window is a lift."""
import os
import unittest
from unittest import mock

import app.debounce as debounce
import app.lego as lego

TAG = '042b4a99c62a81'
OTHER = '04a68312fe4a80'
URL = 'https://tv.apple.com/us/movie/elf/umc.cmc.2glvfz5oq8sdsgbmg1ws0ucuv'


class FakeClock():
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class WindowSecondsTests(unittest.TestCase):
    def test_default_when_missing_or_junk(self):
        for value in (None, 'soon', [], {}, float('nan')):
            self.assertEqual(debounce.window_seconds(value), 1.5, value)

    def test_numbers_and_numeric_strings(self):
        self.assertEqual(debounce.window_seconds(2), 2.0)
        self.assertEqual(debounce.window_seconds('0.5'), 0.5)

    def test_zero_disables(self):
        self.assertEqual(debounce.window_seconds(0), 0.0)
        self.assertEqual(debounce.window_seconds(False), 0.0)  # YAML `off`

    def test_yaml_on_is_the_default_not_one_second(self):
        self.assertEqual(debounce.window_seconds(True), 1.5)   # float(True) would be 1.0

    def test_clamped(self):
        self.assertEqual(debounce.window_seconds(-3), 0.0)
        self.assertEqual(debounce.window_seconds(3600), debounce.MAX_SECONDS)


class TagDebouncerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.d = debounce.TagDebouncer(clock=self.clock)

    def test_real_lift_fires_once_after_the_window(self):
        self.assertEqual(self.d.removed(TAG, 2, 1.5), [])
        self.clock.advance(1.4)
        self.assertEqual(self.d.due(), [])
        self.clock.advance(0.2)
        self.assertEqual(self.d.due(), [(TAG, 2)])
        self.clock.advance(60)
        self.assertEqual(self.d.due(), [])
        self.assertEqual(self.d.pending(), [])

    def test_removal_fires_with_no_further_packets(self):
        """Nothing but read timeouts after the lift: polling due() alone
        gives the removal back, exactly once."""
        self.d.removed(TAG, 2, 1.5)
        fired = []
        for _ in range(30):  # 3 s of 100 ms read timeouts
            self.clock.advance(0.1)
            fired += self.d.due()
        self.assertEqual(fired, [(TAG, 2)])

    def test_flap_inside_the_window_fires_nothing(self):
        self.d.removed(TAG, 2, 1.5)
        self.clock.advance(0.3)
        back = self.d.added(TAG, 2)
        self.assertTrue(back.flap)
        self.assertEqual(back.from_pad, 2)
        self.assertEqual(back.removals, [])
        self.clock.advance(60)
        self.assertEqual(self.d.due(), [])

    def test_flap_onto_another_pad_is_still_a_flap(self):
        self.d.removed(TAG, 2, 1.5)
        back = self.d.added(TAG, 1)
        self.assertTrue(back.flap)
        self.assertEqual(back.from_pad, 2)

    def test_queued_pair_read_back_to_back_after_a_long_block(self):
        """The loop sat 9 s in a TV launch; the pad queued removed+added
        meanwhile. The window runs from the READ of the removed, so the pair
        collapses however long ago the tag really blipped."""
        self.assertFalse(self.d.added(TAG, 2).flap)  # the placement that launches
        self.clock.advance(9.0)                      # blocked in the launch
        self.assertEqual(self.d.due(), [])
        self.assertEqual(self.d.removed(TAG, 2, 1.5), [])
        self.clock.advance(0.001)
        self.assertEqual(self.d.due(), [])
        self.assertTrue(self.d.added(TAG, 2).flap)
        self.assertEqual(self.d.due(), [])

    def test_added_cancels_a_removal_already_past_its_deadline(self):
        """A held removal past its deadline that due() was never asked about
        means the loop was busy: the `added` read next was queued all along,
        so it is a flap, not "window expired"."""
        self.d.removed(TAG, 2, 1.5)
        self.clock.advance(9.0)  # no due() in between: the loop was blocked
        self.assertTrue(self.d.added(TAG, 2).flap)
        self.assertEqual(self.d.due(), [])

    def test_queued_burst_added_removed_added_runs_once(self):
        first = self.d.added(TAG, 2)
        self.assertFalse(first.flap)      # the one real placement
        self.assertEqual(first.removals, [])
        self.clock.advance(9.0)           # its launch
        self.d.due()
        self.assertEqual(self.d.removed(TAG, 2, 1.5), [])
        self.assertTrue(self.d.added(TAG, 2).flap)
        self.assertEqual(self.d.removed(TAG, 2, 1.5), [])
        self.assertTrue(self.d.added(TAG, 2).flap)
        self.clock.advance(60)
        self.assertEqual(self.d.due(), [])  # tag present, nothing pending

    def test_different_tag_applies_the_held_removal_first(self):
        self.d.removed(TAG, 2, 1.5)
        self.clock.advance(0.2)
        back = self.d.added(OTHER, 1)
        self.assertFalse(back.flap)
        self.assertEqual(back.removals, [(TAG, 2)])
        self.assertEqual(self.d.pending(), [])
        # the first tag coming back later is a fresh placement, not a flap
        self.assertFalse(self.d.added(TAG, 2).flap)

    def test_two_tags_are_held_independently(self):
        self.d.removed(TAG, 2, 1.5)
        self.clock.advance(1.0)
        self.d.removed(OTHER, 1, 1.5)
        self.assertTrue(self.d.added(OTHER, 1).flap)
        self.assertEqual(self.d.pending(), [TAG])
        self.clock.advance(0.6)
        self.assertEqual(self.d.due(), [(TAG, 2)])

    def test_held_removals_are_put_off_by_the_time_the_loop_was_busy(self):
        """due() hands a lift to the loop; applying it may block (lightshow
        join, player calls) while another tag's `added` queues up behind
        stray packets. That other tag must not expire on the stale clock -
        but it keeps what was left of its window, it does not get a new one."""
        self.d.removed(OTHER, 1, 1.5)
        self.clock.advance(1.0)
        self.d.removed(TAG, 2, 1.5)         # due at +2.5
        self.clock.advance(0.6)
        self.assertEqual(self.d.due(), [(OTHER, 1)])
        self.clock.advance(5.0)             # applying that lift blocked
        self.assertEqual(self.d.due(), [])  # TAG: 0.9 s of its window still to run
        self.clock.advance(0.8)
        self.assertEqual(self.d.due(), [])
        self.clock.advance(0.2)
        self.assertEqual(self.d.due(), [(TAG, 2)])

    def test_second_figure_put_back_after_its_window_is_a_placement(self):
        """Two figures lifted 1 s apart, the loop never blocked. The first
        lift taking effect must not hand the second a new window: put back
        1.9 s after its own lift (window 1.5) it is a real placement."""
        self.d.removed(OTHER, 1, 1.5)
        fired = []
        for tick in range(1, 30):           # 100 ms read timeouts
            self.clock.advance(0.1)
            fired += self.d.due()
            if tick == 10:
                self.d.removed(TAG, 2, 1.5)  # lifted at +1.0
            if tick == 29:                   # put back at +2.9
                back = self.d.added(TAG, 2)
        self.assertEqual(fired, [(OTHER, 1), (TAG, 2)])
        self.assertFalse(back.flap)
        self.assertEqual(back.removals, [])

    def test_zero_window_is_the_old_behaviour(self):
        self.assertEqual(self.d.removed(TAG, 2, 0), [(TAG, 2)])
        self.assertEqual(self.d.pending(), [])
        back = self.d.added(TAG, 2)
        self.assertFalse(back.flap)
        self.assertEqual(back.removals, [])
        self.assertEqual(self.d.due(), [])

    def test_removed_twice_keeps_the_first_deadline(self):
        self.d.removed(TAG, 2, 1.5)
        self.clock.advance(1.0)
        self.d.removed(TAG, 1, 1.5)
        self.clock.advance(0.6)
        self.assertEqual(self.d.due(), [(TAG, 1)])

    def test_flap_log_is_rate_limited_with_a_count(self):
        def flap():
            self.d.removed(TAG, 2, 1.5)
            return self.d.added(TAG, 2).log_count

        self.assertEqual(flap(), 1)  # the first flap is logged at once
        for _ in range(5):
            self.clock.advance(9)
            self.assertEqual(flap(), 0)
        self.clock.advance(20)       # 65 s after the logged one
        self.assertEqual(flap(), 6)  # this flap + the 5 kept quiet
        self.clock.advance(1)
        self.assertEqual(flap(), 0)

    def test_flap_log_is_per_tag(self):
        self.d.removed(TAG, 2, 1.5)
        self.assertEqual(self.d.added(TAG, 2).log_count, 1)
        self.d.removed(OTHER, 1, 1.5)
        self.assertEqual(self.d.added(OTHER, 1).log_count, 1)


class _Done(Exception):
    """Ends Base.startLego's endless loop when the scripted events run out."""


class FakePad():
    """Stands in for Dimensions: update_nfc() plays a script. An item is an
    event string, None (a read timeout) or a number (a read timeout after
    that many seconds on the fake clock)."""

    def __init__(self, script, clock):
        self.script = list(script)
        self.clock = clock
        self.dev = object()
        self.pad_colours = {}
        self.paints = []
        self.paint_times = []  # fake-clock time of each paint

    def reconnect(self):
        return False

    def update_nfc(self):
        if not self.script:
            raise _Done()
        item = self.script.pop(0)
        if isinstance(item, (int, float)):
            self.clock.advance(item)
            return None
        return item

    def switch_pad(self, pad, colour):
        for p in ((1, 2, 3) if pad == 0 else (pad,)):
            self.pad_colours[p] = colour
        self.paints.append((pad, tuple(colour)))
        self.paint_times.append(self.clock.now)

    def flash_pad(self, **kwargs):
        self.paints.append(('flash', kwargs.get('pad')))


class FakeTags():
    tags = {}

    def __init__(self):
        self.tags = dict(FakeTags.tags)
        self.loaded = 0

    def load_tags(self):
        self.loaded += 1
        return self.tags if self.loaded == 1 else None


class PadLoopTests(unittest.TestCase):
    """Base.startLego driven by scripted pad events and a fake clock."""

    BLUE, PURPLE, GREEN, RED = (0, 0, 255), (255, 0, 255), (0, 255, 0), (255, 0, 0)

    def run_loop(self, script, **top_level):
        FakeTags.tags = dict({'lights': True,
                              'identifier': {TAG: {'name': 'Elf', 'deeplink': URL}}}, **top_level)
        self.clock = FakeClock()
        self.pad = FakePad(script, self.clock)
        base = lego.Base.__new__(lego.Base)
        for name, colour in (('OFF', [0, 0, 0]), ('RED', [255, 0, 0]), ('GREEN', [0, 255, 0]),
                             ('BLUE', [0, 0, 255]), ('PURPLE', [255, 0, 255])):
            setattr(base, name, colour)
        self.launches = []
        self.pauses = []

        def launch(url, **_kwargs):
            self.launches.append(url)
            self.clock.advance(9.0)  # a cold launch blocks the loop this long
            return True

        def pause():
            self.pauses.append(self.clock.now)
            return True

        patches = [
            mock.patch.object(lego.nfctags, 'Tags', FakeTags),
            mock.patch.object(lego, 'Dimensions', lambda: self.pad),
            mock.patch.object(lego.debounce, 'TagDebouncer',
                              lambda real=debounce.TagDebouncer: real(clock=self.clock)),
            mock.patch.object(lego.Base, 'initMp3', lambda self: None),
            mock.patch.object(lego.Base, 'switchHdmiToAppleTv', lambda self, tags: False),
            mock.patch.object(lego.homepod, 'warm_up'),
            mock.patch.object(lego.homepod, 'stop'),
            mock.patch.object(lego.spotify, 'activated', return_value=False),
            mock.patch.object(lego.appletv, 'activated', return_value=True),
            mock.patch.object(lego.appletv, 'load_config'),
            mock.patch.object(lego.appletv, 'reset_config'),
            mock.patch.object(lego.appletv, 'is_on_sync', return_value=True),
            mock.patch.object(lego.appletv, 'launch_deeplink', side_effect=launch),
            mock.patch.object(lego.appletv, 'pause', side_effect=pause),
            mock.patch.object(lego, 'run_tag_hook'),
            mock.patch.object(lego, '_pads_off', False),
            mock.patch.dict(os.environ, {'MUSICFIG_ON_TAG_CMD': 'wake-the-wall-display'}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.hook = lego.run_tag_hook
        self.base = base
        with self.assertRaises(_Done):
            base.startLego()
        thread = getattr(base, 'appletv_pause_thread', None)
        if thread is not None:
            thread.join(5)
        return base

    def test_flapping_tag_launches_once_and_is_never_paused(self):
        """The game-room journal of 2026-12-16, replayed: the sticker blips
        twice during the launch (queued, read back to back afterwards) and
        twice more while the film plays."""
        with self.assertLogs('app.lego', level='INFO') as logs:
            self.run_loop(['added:2:' + TAG,
                           'removed:2:' + TAG, 'added:2:' + TAG,
                           'removed:2:' + TAG, 'added:2:' + TAG,
                           3.0,
                           'removed:2:' + TAG, 0.1, 0.1, 'added:2:' + TAG,
                           'removed:2:' + TAG, 0.1, 'added:2:' + TAG,
                           5.0, 5.0])
        self.assertEqual(self.launches, [URL])
        self.assertEqual(self.pauses, [])
        self.assertEqual(self.hook.call_count, 1)
        # blue (tap registered), purple (playing), and never repainted after
        self.assertEqual(self.pad.paints, [(0, self.GREEN), (2, self.BLUE), (2, self.PURPLE)])
        flap_lines = [line for line in logs.output if 'flap suppressed' in line]
        self.assertEqual(len(flap_lines), 1, logs.output)  # 4 flaps, one line
        self.assertIn('tag %s on pad 2' % TAG, flap_lines[0])

    def test_real_lift_pauses_once_after_the_window_with_no_packets(self):
        self.run_loop(['added:2:' + TAG, 1.0, 'removed:2:' + TAG] + [0.1] * 30)
        self.assertEqual(self.launches, [URL])
        self.assertEqual(len(self.pauses), 1)
        self.assertEqual(self.pad.paints[-1], (2, self.GREEN))
        # launch ends at +9 s, 1 s of film, then the lift takes 1.5 s to count
        # (the idle paint is the last step of the lift, on the loop's thread)
        self.assertAlmostEqual(self.pad.paint_times[-1] - 1000.0, 9.0 + 1.0 + 1.5, places=3)
        self.assertEqual(self.pad.paints.count((2, self.GREEN)), 1)

    def test_lift_and_put_back_after_the_window_resumes(self):
        self.run_loop(['added:2:' + TAG, 1.0, 'removed:2:' + TAG, 1.0, 1.0, 'added:2:' + TAG, 0.1])
        self.assertEqual(self.launches, [URL])  # same figure: resume, no relaunch
        self.assertEqual(len(self.pauses), 2)   # the lift's pause + the resume toggle
        self.assertEqual(self.hook.call_count, 2)
        self.assertEqual(self.pad.paints[-1], (2, self.PURPLE))

    def test_debounce_off_is_the_old_behaviour(self):
        self.run_loop(['added:2:' + TAG, 'removed:2:' + TAG, 'added:2:' + TAG, 0.1],
                      tag_debounce_seconds=0)
        self.assertEqual(self.launches, [URL])
        self.assertEqual(len(self.pauses), 2)   # paused at once, then resumed
        self.assertEqual(self.hook.call_count, 2)
        self.assertEqual(self.pad.paints, [(0, self.GREEN), (2, self.BLUE), (2, self.PURPLE),
                                           (2, self.GREEN), (2, self.BLUE), (2, self.PURPLE)])

    def test_window_comes_from_tags_yml(self):
        self.run_loop(['added:2:' + TAG, 'removed:2:' + TAG, 3.0, 'added:2:' + TAG, 0.1],
                      tag_debounce_seconds=5)
        self.assertEqual(self.pauses, [])       # 3 s gone is still inside a 5 s window
        self.assertEqual(self.hook.call_count, 1)

    def test_different_tag_while_a_removal_is_held(self):
        """The held lift is applied first (the film pauses, its pad goes
        idle), then the new tag is handled as any placement."""
        self.run_loop(['added:2:' + TAG, 'removed:2:' + TAG, 0.2, 'added:1:' + OTHER, 0.1])
        self.assertEqual(len(self.pauses), 1)
        self.assertEqual(self.hook.call_count, 2)
        # ..., film's pad back to idle, new pad blue then red (unknown tag)
        self.assertEqual(self.pad.paints[-3:], [(2, self.GREEN), (1, self.BLUE), (1, self.RED)])

    def test_removal_of_a_tag_that_is_not_current_only_idles_its_pad(self):
        self.run_loop(['added:2:' + TAG, 'added:1:' + OTHER, 'removed:1:' + OTHER, 0.5,
                       'added:1:' + OTHER, 'removed:1:' + OTHER] + [0.1] * 20)
        self.assertEqual(self.pauses, [])       # the film is never touched
        self.assertEqual(self.launches, [URL])
        # the unknown tag's pad: blue, red, (flap: untouched), idle once it is really gone
        self.assertEqual([p for p in self.pad.paints if p[0] == 1],
                         [(1, self.BLUE), (1, self.RED), (1, self.GREEN)])

    def test_flap_onto_another_pad_moves_the_colour(self):
        self.run_loop(['added:2:' + TAG, 'removed:2:' + TAG, 'added:1:' + TAG, 0.1])
        self.assertEqual(self.launches, [URL])
        self.assertEqual(self.pauses, [])
        self.assertEqual(self.pad.paints[-2:], [(2, self.GREEN), (1, self.PURPLE)])

    def test_flap_onto_another_pad_with_no_colour_on_record_paints_blue(self):
        base = lego.Base.__new__(lego.Base)
        base.BLUE = [0, 0, 255]
        base.base = FakePad([], FakeClock())
        base.tagFlapped(TAG, 1, debounce.Added(True, 2, 0, []), [0, 255, 0])
        self.assertEqual(base.base.paints, [(2, self.GREEN), (1, self.BLUE)])

    def test_two_figures_lifted_a_second_apart_second_put_back_late(self):
        """The first lift taking effect must not restart the second one's
        window: back 1.9 s after its lift, the second figure is placed
        again (hook, blue, its action), not swallowed as a flap."""
        self.run_loop(['added:2:' + TAG, 'added:1:' + OTHER,
                       'removed:2:' + TAG] + [0.1] * 10 + ['removed:1:' + OTHER] + [0.1] * 19
                      + ['added:1:' + OTHER, 0.1])
        self.assertEqual(self.hook.call_count, 3)
        self.assertEqual([p for p in self.pad.paints if p[0] == 1],
                         [(1, self.BLUE), (1, self.RED), (1, self.GREEN), (1, self.BLUE), (1, self.RED)])

    def test_placement_waits_for_the_pause_of_a_lift_it_applied(self):
        """A different tag placed while a lift is still held applies that
        lift on the spot; its Apple TV pause runs on a thread and must have
        landed before the new tag's action can launch anything (disney and
        netflix launches do not wait for it themselves)."""
        order = []
        real_wait = lego.Base.waitAppleTvPause

        def wait(base):
            real_wait(base)
            order.append('waited, pauses=%d' % len(self.pauses))

        with mock.patch.object(lego.Base, 'waitAppleTvPause', wait):
            self.run_loop(['added:2:' + TAG, 'removed:2:' + TAG, 0.2, 'added:1:' + OTHER, 0.1])
        # the first placement's own resume check waited with nothing paused;
        # the second placement waited until the applied lift's pause was sent
        self.assertEqual(order, ['waited, pauses=0', 'waited, pauses=1'])


if __name__ == '__main__':
    unittest.main()
