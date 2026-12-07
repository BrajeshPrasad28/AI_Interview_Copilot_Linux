import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import cairo

from run import (
    _WindowDragState,
    _attach_gtk_drag_tracker,
    _detect_legacy_xwayland_pass_through_blocker,
    _get_gobject_pointer,
    _install_wayland_drag_script,
    _is_wayland_backend,
    _is_wayland_window,
    _prepare_linux_gtk_environment,
    _set_gtk_window_pass_through,
    _start_gtk_window_drag,
    _sync_wayland_wl_surface_input_region,
    main,
)


class FakeDisplay:
    def __init__(self, supports_shapes=True):
        self.supports_shapes = supports_shapes
        self.flushed = 0
        self.synced = 0

    def supports_input_shapes(self):
        return self.supports_shapes

    def flush(self):
        self.flushed += 1

    def sync(self):
        self.synced += 1


class X11Display(FakeDisplay):
    pass


class FakeGdkWindow:
    def __init__(self, children=None, display=None, width=800, height=600):
        self.pass_through = False
        self.children = children or []
        self.display = display
        self.width = width
        self.height = height
        self.input_shapes = []
        self.invalidated = []

    def invalidate_rect(self, rect, invalidate_children):
        self.invalidated.append((rect, invalidate_children))

    def get_display(self):
        return self.display

    def get_width(self):
        return self.width

    def get_height(self):
        return self.height

    def input_shape_combine_region(self, region, offset_x, offset_y):
        # Match Gdk-3.0.typelib (shape_region may_be_null=False).
        if region is None:
            raise TypeError("Argument 1 does not allow None as a value")
        self.input_shapes.append((region, offset_x, offset_y))

    def set_pass_through(self, enabled):
        self.pass_through = enabled

    def get_pass_through(self):
        return self.pass_through

    def get_children(self):
        return self.children


class X11Window(FakeGdkWindow):
    pass


class FakeWidget:
    def __init__(self, has_window=True, children=None):
        self.has_window = has_window
        self.children = children or []
        self.input_shapes = []

    def get_has_window(self):
        return self.has_window

    def get_children(self):
        return self.children

    def input_shape_combine_region(self, region):
        self.input_shapes.append(region)


class FakeGtkWindow(FakeWidget):
    def __init__(self, gdk_window, children=None):
        super().__init__(has_window=True, children=children)
        self.gdk_window = gdk_window
        self.accept_focus = True
        self.visible = True
        self.position = (120, 80)
        self.keep_above = False
        self.skip_taskbar = False
        self.draw_count = 0
        self.events = []
        self.drag_calls = []
        self.connected_signals = {}

    def connect(self, signal_name, callback):
        self.connected_signals.setdefault(signal_name, []).append(callback)
        return len(self.connected_signals[signal_name])

    def begin_move_drag(self, button, root_x, root_y, timestamp):
        self.drag_calls.append((button, root_x, root_y, timestamp))

    def get_window(self):
        return self.gdk_window

    def set_accept_focus(self, accept):
        self.accept_focus = accept
        self.events.append(("accept_focus", accept))

    def get_visible(self):
        return self.visible

    def get_position(self):
        return self.position

    def move(self, x, y):
        self.position = (x, y)
        self.events.append(("move", x, y))

    def hide(self):
        self.visible = False
        self.events.append("hide")

    def show(self):
        self.visible = True
        self.events.append("show")

    def set_keep_above(self, above):
        self.keep_above = above
        self.events.append(("keep_above", above))

    def set_skip_taskbar_hint(self, skip):
        self.skip_taskbar = skip
        self.events.append(("skip_taskbar", skip))

    def queue_draw(self):
        self.draw_count += 1


class GtkClickThroughTests(unittest.TestCase):
    def test_sets_and_clears_input_shapes_without_passing_null_to_gdk_window(self):
        display = FakeDisplay(supports_shapes=True)
        nested_child = FakeGdkWindow(display=display, width=780, height=580)
        child = FakeGdkWindow([nested_child], display=display, width=790, height=590)
        gdk_window = FakeGdkWindow([child], display=display, width=800, height=600)
        webview_widget = FakeWidget(has_window=True)
        no_window_container = FakeWidget(has_window=False, children=[webview_widget])
        gtk_window = FakeGtkWindow(gdk_window, children=[no_window_container])

        def run_on_gui_thread(callback):
            callback()

        _set_gtk_window_pass_through(gtk_window, True, run_on_gui_thread)

        self.assertFalse(gtk_window.accept_focus)
        self.assertEqual(gtk_window.draw_count, 1)
        self.assertEqual(display.flushed, 1)

        self.assertEqual(len(gtk_window.input_shapes), 1)
        self.assertIsInstance(gtk_window.input_shapes[0], cairo.Region)
        self.assertEqual(gtk_window.input_shapes[0].num_rectangles(), 0)
        self.assertEqual(webview_widget.input_shapes[0].num_rectangles(), 0)
        self.assertEqual(no_window_container.input_shapes, [])

        for win in (gdk_window, child, nested_child):
            self.assertTrue(win.get_pass_through())
            region, ox, oy = win.input_shapes[-1]
            self.assertEqual(region.num_rectangles(), 0)
            self.assertEqual((ox, oy), (0, 0))

        # Disable must not pass None to Gdk.Window.input_shape_combine_region.
        _set_gtk_window_pass_through(gtk_window, False, run_on_gui_thread)

        self.assertTrue(gtk_window.accept_focus)
        self.assertEqual(gtk_window.draw_count, 2)
        self.assertEqual(display.flushed, 2)
        self.assertIsNone(gtk_window.input_shapes[-1])
        self.assertIsNone(webview_widget.input_shapes[-1])
        for win in (gdk_window, child, nested_child):
            self.assertFalse(win.get_pass_through())
            region, ox, oy = win.input_shapes[-1]
            self.assertIsInstance(region, cairo.Region)
            self.assertEqual(region.num_rectangles(), 1)
            rect = region.get_rectangle(0)
            self.assertEqual((rect.x, rect.y, rect.width, rect.height), (0, 0, win.width, win.height))
            self.assertEqual((ox, oy), (0, 0))

    def test_x11_window_unmaps_and_remaps_when_enabling_pass_through(self):
        display = X11Display(supports_shapes=True)
        gdk_window = X11Window(display=display)
        gtk_window = FakeGtkWindow(gdk_window)

        with patch.dict(os.environ, {"WAYLAND_DISPLAY": ""}, clear=False):
            _set_gtk_window_pass_through(gtk_window, True, lambda cb: cb())

        self.assertEqual(display.synced, 1)
        self.assertTrue(gtk_window.visible)
        self.assertEqual(gtk_window.position, (120, 80))
        self.assertTrue(gtk_window.keep_above)
        self.assertTrue(gtk_window.skip_taskbar)
        self.assertLess(gtk_window.events.index("hide"), gtk_window.events.index("show"))
        self.assertIn(("move", 120, 80), gtk_window.events)

        gtk_window.events.clear()
        with patch.dict(os.environ, {"WAYLAND_DISPLAY": ""}, clear=False):
            _set_gtk_window_pass_through(gtk_window, False, lambda cb: cb())
        self.assertNotIn("hide", gtk_window.events)
        self.assertNotIn("show", gtk_window.events)

    def test_detects_legacy_xwayland_and_preserves_modern_or_xorg(self):
        x11_display = X11Display(supports_shapes=True)
        x11_window = X11Window(display=x11_display)
        wayland_display = FakeDisplay(supports_shapes=True)
        wayland_window = FakeGdkWindow(display=wayland_display)

        blocker = _detect_legacy_xwayland_pass_through_blocker(
            x11_window,
            x11_display,
            wayland_display="wayland-0",
            vendor_release_lookup=lambda: 12201001,
        )
        self.assertIsNotNone(blocker)
        self.assertIn("--wayland", blocker)
        self.assertIn("Ubuntu on Xorg", blocker)

        self.assertIsNone(
            _detect_legacy_xwayland_pass_through_blocker(
                x11_window,
                x11_display,
                wayland_display="",
                vendor_release_lookup=lambda: 12201001,
            )
        )
        self.assertIsNone(
            _detect_legacy_xwayland_pass_through_blocker(
                x11_window,
                x11_display,
                wayland_display="wayland-0",
                vendor_release_lookup=lambda: 12302000,
            )
        )
        self.assertIsNone(
            _detect_legacy_xwayland_pass_through_blocker(
                wayland_window,
                wayland_display,
                wayland_display="wayland-0",
                vendor_release_lookup=lambda: 12201001,
            )
        )

    def test_legacy_xwayland_blocker_rejects_without_mutating_window(self):
        display = X11Display(supports_shapes=True)
        gdk_window = X11Window(display=display)
        gtk_window = FakeGtkWindow(gdk_window)

        with self.assertRaisesRegex(RuntimeError, "--wayland"):
            _set_gtk_window_pass_through(
                gtk_window,
                True,
                lambda cb: cb(),
                xwayland_blocker_check=lambda win, disp: "blocked: relaunch with --wayland",
            )

        self.assertTrue(gtk_window.accept_focus)
        self.assertTrue(gtk_window.visible)
        self.assertEqual(gdk_window.input_shapes, [])
        self.assertEqual(gtk_window.events, [])

    def test_wayland_backend_selection_and_environment_preservation(self):
        with patch.dict(
            os.environ,
            {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"},
            clear=False,
        ):
            os.environ.pop("GDK_BACKEND", None)
            _prepare_linux_gtk_environment(vendor_release_lookup=lambda: 12201001)
            self.assertEqual(os.environ.get("GDK_BACKEND"), "wayland,x11")
            self.assertTrue(_is_wayland_backend())

            os.environ.pop("GDK_BACKEND", None)
            _prepare_linux_gtk_environment(vendor_release_lookup=lambda: 12302000)
            self.assertEqual(os.environ.get("GDK_BACKEND"), "x11,wayland")
            self.assertFalse(_is_wayland_backend())

            os.environ["GDK_BACKEND"] = "wayland"
            _prepare_linux_gtk_environment(vendor_release_lookup=lambda: 12302000)
            self.assertEqual(os.environ.get("GDK_BACKEND"), "wayland")
            self.assertTrue(_is_wayland_backend())

            os.environ["GDK_BACKEND"] = "x11"
            _prepare_linux_gtk_environment(vendor_release_lookup=lambda: 12201001)
            self.assertEqual(os.environ.get("GDK_BACKEND"), "x11")
            self.assertFalse(_is_wayland_backend())

        self.assertTrue(_is_wayland_backend(gdk_backend="", wayland_display="wayland-0", x11_display=""))
        self.assertFalse(_is_wayland_backend(gdk_backend="", wayland_display="wayland-0", x11_display=":0"))

    def test_wayland_and_x11_cli_flags_set_gdk_backend(self):
        fake_sock = MagicMock()
        fake_sock.getsockname.return_value = ("127.0.0.1", 18080)
        for flag, expected_backend in (("--wayland", "wayland"), ("--x11", "x11")):
            with (
                tempfile.TemporaryDirectory() as tmpdir,
                patch.dict(
                    os.environ,
                    {"GDK_BACKEND": "x11,wayland", "XDG_DATA_HOME": tmpdir},
                    clear=False,
                ),
                patch("run.acquire_single_instance_lock", return_value=None),
                patch("run.bind_server_socket", return_value=fake_sock),
                patch("run.start_desktop_window") as start_window,
                patch.object(sys, "argv", ["run.py", flag]),
            ):
                main()
                self.assertEqual(os.environ.get("GDK_BACKEND"), expected_backend)
            start_window.assert_called_once()

    def test_pass_through_invokes_wayland_wl_surface_sync_and_invalidates(self):
        WaylandDisplay = type("GdkWaylandDisplay", (FakeDisplay,), {})
        WaylandWindow = type("GdkWaylandWindow", (FakeGdkWindow,), {})

        display = WaylandDisplay(supports_shapes=True)
        gdk_window = WaylandWindow(display=display)
        gtk_window = FakeGtkWindow(gdk_window)
        sync_calls = []

        self.assertTrue(_is_wayland_window(gdk_window, display))
        self.assertFalse(_sync_wayland_wl_surface_input_region(gdk_window, display, True))
        self.assertIsNone(_get_gobject_pointer(gdk_window))

        _set_gtk_window_pass_through(
            gtk_window,
            True,
            lambda cb: cb(),
            wayland_input_sync=lambda win, disp, enabled: sync_calls.append((win, disp, enabled)) or True,
        )
        _set_gtk_window_pass_through(
            gtk_window,
            False,
            lambda cb: cb(),
            wayland_input_sync=lambda win, disp, enabled: sync_calls.append((win, disp, enabled)) or True,
        )

        self.assertEqual(sync_calls, [(gdk_window, display, True), (gdk_window, display, False)])
        self.assertEqual(gdk_window.invalidated, [(None, True), (None, True)])

        # X11 windows must not invoke Wayland wl_surface synchronization.
        x11_sync_calls = []
        x11_display = X11Display(supports_shapes=True)
        x11_window = X11Window(display=x11_display)
        with patch.dict(os.environ, {"WAYLAND_DISPLAY": ""}, clear=False):
            _set_gtk_window_pass_through(
                FakeGtkWindow(x11_window),
                True,
                lambda cb: cb(),
                wayland_input_sync=lambda win, disp, enabled: x11_sync_calls.append(enabled) or True,
            )
        self.assertEqual(x11_sync_calls, [])

    def test_wayland_drag_tracker_records_button_one_and_starts_move_drag(self):
        wayland_display = FakeDisplay(supports_shapes=True)
        wayland_window = FakeGdkWindow(display=wayland_display)
        child_widget = FakeWidget(has_window=True)
        child_widget.connected_signals = {}
        child_widget.connect = lambda sig, cb: child_widget.connected_signals.setdefault(sig, []).append(cb)
        gtk_window = FakeGtkWindow(wayland_window, children=[child_widget])

        state = _WindowDragState()
        connected = _attach_gtk_drag_tracker(gtk_window, state)
        self.assertIn(gtk_window, connected)
        self.assertIn(child_widget, connected)

        cb = gtk_window.connected_signals["button-press-event"][0]
        # Right click is ignored.
        self.assertFalse(cb(gtk_window, SimpleNamespace(button=3, x_root=50.0, y_root=60.0, time=111)))
        self.assertEqual((state.root_x, state.root_y, state.timestamp), (0, 0, 0))

        # Left click updates move coordinates.
        self.assertFalse(cb(gtk_window, SimpleNamespace(button=1, x_root=140.4, y_root=88.6, time=4242)))
        self.assertTrue(_start_gtk_window_drag(gtk_window, state, lambda fn: fn()))
        self.assertEqual(gtk_window.drag_calls, [(1, 140, 89, 4242)])

        # X11 window is skipped cleanly by _start_gtk_window_drag.
        x11_window = FakeGtkWindow(X11Window(display=X11Display()))
        self.assertTrue(_start_gtk_window_drag(x11_window, state, lambda fn: fn()))
        self.assertEqual(x11_window.drag_calls, [])

    def test_install_wayland_drag_script_evaluates_js_once_compatible(self):
        evaluated = []
        fake_window = SimpleNamespace(evaluate_js=lambda script: evaluated.append(script))
        _install_wayland_drag_script(fake_window)
        self.assertEqual(len(evaluated), 1)
        self.assertIn(".pywebview-drag", evaluated[0])
        self.assertIn("start_window_drag", evaluated[0])

    def test_rejects_display_without_input_shape_support(self):
        display = FakeDisplay(supports_shapes=False)
        gdk_window = FakeGdkWindow(display=display)
        gtk_window = FakeGtkWindow(gdk_window)

        with self.assertRaisesRegex(RuntimeError, "does not support click-through"):
            _set_gtk_window_pass_through(gtk_window, True, lambda callback: callback())

        self.assertTrue(gtk_window.accept_focus)
        self.assertEqual(gdk_window.input_shapes, [])

    def test_reports_unrealized_gtk_window(self):
        gtk_window = FakeGtkWindow(None)

        with self.assertRaisesRegex(RuntimeError, "not realized"):
            _set_gtk_window_pass_through(gtk_window, True, lambda callback: callback())

    def test_cancelled_timeout_does_not_apply_late_change(self):
        gdk_window = FakeGdkWindow()
        gtk_window = FakeGtkWindow(gdk_window)
        callbacks = []

        with self.assertRaisesRegex(RuntimeError, "Timed out"):
            _set_gtk_window_pass_through(
                gtk_window,
                True,
                callbacks.append,
                timeout=0.001,
            )

        callbacks[0]()
        self.assertFalse(gdk_window.get_pass_through())
        self.assertEqual(gdk_window.input_shapes, [])

    def test_wayland_sync_failure_raises_when_visible_and_tolerates_hidden_disable(self):
        display = FakeDisplay(supports_shapes=True)
        visible_gdk = FakeGdkWindow(display=display)
        visible_gtk = FakeGtkWindow(visible_gdk)
        visible_gtk.get_mapped = lambda: True

        with self.assertRaisesRegex(RuntimeError, "Failed to synchronize Wayland"):
            _set_gtk_window_pass_through(
                visible_gtk,
                True,
                lambda cb: cb(),
                wayland_input_sync=lambda win, disp, enabled: False,
                wayland_repick=lambda *args: None,
            )

        hidden_gdk = FakeGdkWindow(display=display)
        hidden_gtk = FakeGtkWindow(hidden_gdk)
        hidden_gtk.get_mapped = lambda: False

        # Auto-disabling click-through after hide/unmap must not crash when wl_surface is absent.
        _set_gtk_window_pass_through(
            hidden_gtk,
            False,
            lambda cb: cb(),
            wayland_input_sync=lambda win, disp, enabled: False,
            wayland_repick=lambda *args: None,
        )
        self.assertFalse(hidden_gdk.get_pass_through())

    def test_wayland_syncs_unique_surfaces_and_triggers_repick_only_on_enable(self):
        display = FakeDisplay(supports_shapes=True)
        child_shared = FakeGdkWindow(display=display)
        child_shared.wl_surface_id = 101
        child_distinct = FakeGdkWindow(display=display)
        child_distinct.wl_surface_id = 202
        root_gdk = FakeGdkWindow(display=display, children=[child_shared, child_distinct])
        root_gdk.wl_surface_id = 101

        gtk_window = FakeGtkWindow(root_gdk)
        sync_calls = []
        repick_calls = []

        _set_gtk_window_pass_through(
            gtk_window,
            True,
            lambda cb: cb(),
            wayland_input_sync=lambda win, disp, en: sync_calls.append((win.wl_surface_id, en)) or True,
            wayland_repick=lambda win, disp, sync_fn: repick_calls.append((win, disp)),
        )
        self.assertEqual(sync_calls, [(101, True), (202, True)])
        self.assertEqual(repick_calls, [(gtk_window, display)])

        _set_gtk_window_pass_through(
            gtk_window,
            False,
            lambda cb: cb(),
            wayland_input_sync=lambda win, disp, en: sync_calls.append((win.wl_surface_id, en)) or True,
            wayland_repick=lambda win, disp, sync_fn: repick_calls.append((win, disp)),
        )
        self.assertEqual(sync_calls, [(101, True), (202, True), (101, False), (202, False)])
        self.assertEqual(len(repick_calls), 1)

        # X11 must never trigger Wayland surface sync or repick.
        x11_display = X11Display(supports_shapes=True)
        x11_gtk = FakeGtkWindow(X11Window(display=x11_display))
        with patch.dict(os.environ, {"WAYLAND_DISPLAY": ""}, clear=False):
            _set_gtk_window_pass_through(
                x11_gtk,
                True,
                lambda cb: cb(),
                wayland_input_sync=lambda *args: sync_calls.append("x11") or True,
                wayland_repick=lambda *args: repick_calls.append("x11"),
            )
        self.assertEqual(len(repick_calls), 1)

    def test_wayland_repick_scheduler_replaces_pending_timer_and_bounces_focus(self):
        from run import _schedule_wayland_pointer_repick

        display = FakeDisplay(supports_shapes=True)
        gdk_window = FakeGdkWindow(display=display)
        gdk_window.set_pass_through(True)
        gtk_window = FakeGtkWindow(gdk_window)

        scheduled = []
        removed = []
        sync_calls = []
        bounced = []
        next_id = iter([11, 22])

        def fake_timeout_add(delay_ms, cb):
            sid = next(next_id)
            scheduled.append((sid, delay_ms, cb))
            return sid

        _schedule_wayland_pointer_repick(
            gtk_window,
            display,
            lambda win, disp, en: sync_calls.append((win, en)) or True,
            timeout_add=fake_timeout_add,
            source_remove=removed.append,
            focus_bounce=lambda win: bounced.append(win) or True,
        )
        _schedule_wayland_pointer_repick(
            gtk_window,
            display,
            lambda win, disp, en: sync_calls.append((win, en)) or True,
            timeout_add=fake_timeout_add,
            source_remove=removed.append,
            focus_bounce=lambda win: bounced.append(win) or True,
        )

        self.assertEqual(removed, [11])
        self.assertEqual(gtk_window._wayland_repick_source_id, 22)

        # If pass-through was disabled before the timer fired, the callback becomes a no-op.
        gdk_window.set_pass_through(False)
        scheduled[-1][2]()
        self.assertEqual(sync_calls, [])
        self.assertEqual(bounced, [])

        # Re-schedule while active: syncs empty region and invokes focus bounce once.
        gdk_window.set_pass_through(True)
        next_id = iter([33])
        _schedule_wayland_pointer_repick(
            gtk_window,
            display,
            lambda win, disp, en: sync_calls.append((win, en)) or True,
            timeout_add=fake_timeout_add,
            source_remove=removed.append,
            focus_bounce=lambda win: bounced.append(win) or True,
        )
        scheduled[-1][2]()
        self.assertEqual(sync_calls, [(gdk_window, True)])
        self.assertEqual(bounced, [gtk_window])
        self.assertIsNone(gtk_window._wayland_repick_source_id)

    def test_wayland_raise_on_click_guard_suspends_restores_and_recovers_stale_state(self):
        import tempfile
        from run import _WaylandRaiseOnClickGuard

        class FakeSettings:
            def __init__(self, initial=True):
                self.values = {"raise-on-click": initial}
                self.sync_calls = 0

            def get_boolean(self, key):
                return self.values[key]

            def set_boolean(self, key, val):
                self.values[key] = val

        def do_sync(s):
            s.sync_calls += 1

        with tempfile.TemporaryDirectory() as tmpdir:
            marker = os.path.join(tmpdir, "raise_guard.state")
            settings = FakeSettings(initial=True)
            guard = _WaylandRaiseOnClickGuard(
                settings_factory=lambda: settings,
                sync_fn=do_sync,
                marker_path=marker,
            )

            self.assertTrue(guard.suspend())
            self.assertFalse(settings.values["raise-on-click"])
            self.assertEqual(settings.sync_calls, 1)
            self.assertTrue(os.path.exists(marker))

            # Second suspend is idempotent.
            self.assertTrue(guard.suspend())
            self.assertEqual(settings.sync_calls, 1)

            self.assertTrue(guard.restore())
            self.assertTrue(settings.values["raise-on-click"])
            self.assertEqual(settings.sync_calls, 2)
            self.assertFalse(os.path.exists(marker))

            # Pre-existing user preference (False) must never be modified.
            user_false = FakeSettings(initial=False)
            guard_false = _WaylandRaiseOnClickGuard(
                settings_factory=lambda: user_false,
                sync_fn=do_sync,
                marker_path=marker,
            )
            self.assertFalse(guard_false.suspend())
            self.assertFalse(user_false.values["raise-on-click"])
            self.assertFalse(os.path.exists(marker))
            self.assertFalse(guard_false.restore())
            self.assertFalse(user_false.values["raise-on-click"])

            # Stale marker left by an unclean exit restores raise-on-click on startup.
            settings.values["raise-on-click"] = False
            with open(marker, "w", encoding="utf-8") as handle:
                handle.write("restore_true\n")
            guard_recover = _WaylandRaiseOnClickGuard(
                settings_factory=lambda: settings,
                sync_fn=do_sync,
                marker_path=marker,
            )
            self.assertTrue(guard_recover.recover_stale())
            self.assertTrue(settings.values["raise-on-click"])
            self.assertFalse(os.path.exists(marker))

    def test_set_gtk_window_pass_through_manages_wayland_raise_guard(self):
        events = []

        class FakeGuard:
            def suspend(self):
                events.append("suspend")
                return True

            def restore(self):
                events.append("restore")
                return True

        display = FakeDisplay(supports_shapes=True)
        gtk_window = FakeGtkWindow(FakeGdkWindow(display=display))
        gtk_window.get_mapped = lambda: True

        # Wayland sync failure must not suspend raise-on-click.
        with self.assertRaisesRegex(RuntimeError, "Failed to synchronize Wayland"):
            _set_gtk_window_pass_through(
                gtk_window,
                True,
                lambda cb: cb(),
                wayland_input_sync=lambda *args: False,
                wayland_repick=lambda *args: None,
                wayland_raise_guard=FakeGuard(),
            )
        self.assertEqual(events, [])

        # Enable suspends, disable restores on Wayland.
        _set_gtk_window_pass_through(
            gtk_window,
            True,
            lambda cb: cb(),
            wayland_input_sync=lambda *args: True,
            wayland_repick=lambda *args: None,
            wayland_raise_guard=FakeGuard(),
        )
        _set_gtk_window_pass_through(
            gtk_window,
            False,
            lambda cb: cb(),
            wayland_input_sync=lambda *args: True,
            wayland_repick=lambda *args: None,
            wayland_raise_guard=FakeGuard(),
        )
        self.assertEqual(events, ["suspend", "restore"])

        # X11 leaves the Wayland raise guard untouched.
        x11_gtk = FakeGtkWindow(X11Window(display=X11Display(supports_shapes=True)))
        with patch.dict(os.environ, {"WAYLAND_DISPLAY": ""}, clear=False):
            _set_gtk_window_pass_through(
                x11_gtk,
                True,
                lambda cb: cb(),
                wayland_raise_guard=FakeGuard(),
            )
        self.assertEqual(events, ["suspend", "restore"])


if __name__ == "__main__":
    unittest.main()
