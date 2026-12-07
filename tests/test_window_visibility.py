import unittest
from unittest.mock import patch

from run import (
    _WindowVisibilityState,
    _activate_x11_window,
    _toggle_gtk_window_visibility,
    main,
)


class FakeGdkWindow:
    def __init__(self, state=0):
        self.state = state

    def get_state(self):
        return self.state


class FakeGtkWindow:
    def __init__(self, visible=True, state=0):
        self.visible = visible
        self.gdk_window = FakeGdkWindow(state)
        self.presented = False

    def get_window(self):
        return self.gdk_window

    def get_visible(self):
        return self.visible

    def hide(self):
        self.visible = False

    def show(self):
        self.visible = True

    def deiconify(self):
        self.gdk_window.state = 0

    def present(self):
        self.presented = True


class GtkWindowVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.visibility_state = _WindowVisibilityState()
        self.activation_calls = []

    def run_toggle(self, window):
        _toggle_gtk_window_visibility(
            window,
            iconified_state=1,
            idle_add=lambda callback: callback(),
            visibility_state=self.visibility_state,
            activate_window=lambda native: self.activation_calls.append(native),
        )

    def test_hotkey_hides_visible_window_and_shows_hidden_window(self):
        window = FakeGtkWindow(visible=True)

        self.run_toggle(window)
        self.assertFalse(window.visible)
        self.assertTrue(self.visibility_state.hidden)

        self.run_toggle(window)
        self.assertTrue(window.visible)
        self.assertTrue(window.presented)
        self.assertFalse(self.visibility_state.hidden)
        self.assertEqual(self.activation_calls, [window])

    def test_hotkey_restores_minimized_window(self):
        window = FakeGtkWindow(visible=True, state=1)

        self.run_toggle(window)

        self.assertTrue(window.visible)
        self.assertEqual(window.gdk_window.state, 0)
        self.assertTrue(window.presented)

    def test_hotkey_restores_app_hidden_window_even_if_wm_state_is_stale(self):
        window = FakeGtkWindow(visible=True)
        self.visibility_state.hidden = True

        self.run_toggle(window)

        self.assertTrue(window.visible)
        self.assertTrue(window.presented)
        self.assertFalse(self.visibility_state.hidden)

    def test_toggle_window_command_does_not_start_app_without_listener(self):
        with (
            patch("run.send_toggle_request", return_value=False) as send_toggle,
            patch(
                "run.acquire_single_instance_lock",
                side_effect=AssertionError("toggle command must not launch the app"),
            ) as acquire_lock,
            patch("sys.argv", ["run.py", "--toggle-window"]),
        ):
            main()

        send_toggle.assert_called_once_with()
        acquire_lock.assert_not_called()

    def test_activate_x11_window_skips_non_x11_wayland_windows(self):
        window = FakeGtkWindow(visible=True)
        with patch("run._send_x11_activation_request") as send_activation:
            self.assertFalse(_activate_x11_window(window))
        send_activation.assert_not_called()


if __name__ == "__main__":
    unittest.main()
