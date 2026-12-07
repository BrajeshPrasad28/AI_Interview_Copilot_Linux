import os
import sys
import socket
import webbrowser
import argparse
import ctypes
import ctypes.util
import logging
import threading
import time
import uvicorn
from dotenv import load_dotenv
from window_toggle_ipc import (
    WindowToggleIpc,
    send_disable_click_through_request,
    send_toggle_request,
)

logger = logging.getLogger(__name__)

# Store application data under the Linux XDG data directory.
_XDG_DATA = os.getenv("XDG_DATA_HOME", os.path.join(os.path.expanduser("~"), ".local", "share"))
APP_DATA_DIR = os.path.join(_XDG_DATA, "InterviewTool")
os.makedirs(APP_DATA_DIR, exist_ok=True)
LOG_FILE_PATH = os.path.join(APP_DATA_DIR, "app.log")
CRASH_LOG_PATH = os.path.join(APP_DATA_DIR, "crash.log")

# Keep diagnostics available when stdout or stderr is not attached.
if sys.stdout is None:
    try:
        sys.stdout = open(LOG_FILE_PATH, "a", encoding="utf-8", buffering=1)
    except Exception:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
elif hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

if sys.stderr is None:
    try:
        sys.stderr = open(LOG_FILE_PATH, "a", encoding="utf-8", buffering=1)
    except Exception:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
elif hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

import traceback
def _global_exception_hook(exc_type, exc_val, exc_tb):
    try:
        with open(CRASH_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"\n--- Crash at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
            traceback.print_exception(exc_type, exc_val, exc_tb, file=f)
    except Exception:
        pass
sys.excepthook = _global_exception_hook

# Load env
load_dotenv(dotenv_path=os.getenv("APP_ENV_FILE") or None)

def get_local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('10.255.255.255', 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip

def bind_server_socket(host: str, preferred_port: int | None = None) -> socket.socket:
    """Reserve a preferred port or let the OS assign a free port silently."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind((host, preferred_port or 0))
    except OSError:
        listener.close()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind((host, 0))
    listener.listen(socket.SOMAXCONN)
    listener.setblocking(False)
    return listener


def _collect_gtk_widgets(root_widget) -> list:
    widgets = []
    pending = [root_widget]
    while pending:
        current = pending.pop()
        widgets.append(current)
        if hasattr(current, "get_children"):
            pending.extend(current.get_children())
    return widgets


_XWAYLAND_INPUT_SHAPE_MIN_RELEASE = 12302000


def _is_x11_window(gdk_window, display) -> bool:
    for obj in (gdk_window, display):
        if obj is not None and "X11" in type(obj).__name__:
            return True
    return False


def _is_wayland_window(gdk_window, display) -> bool:
    if _is_x11_window(gdk_window, display):
        return False
    return any(
        obj is not None and "Wayland" in type(obj).__name__
        for obj in (gdk_window, display)
    )


def _get_gobject_pointer(obj) -> int | None:
    pointer = getattr(obj, "__gpointer__", None)
    if pointer is None:
        return None
    if isinstance(pointer, int):
        return pointer or None
    try:
        ctypes.pythonapi.PyCapsule_GetName.argtypes = [ctypes.py_object]
        ctypes.pythonapi.PyCapsule_GetName.restype = ctypes.c_char_p
        ctypes.pythonapi.PyCapsule_GetPointer.argtypes = [ctypes.py_object, ctypes.c_char_p]
        ctypes.pythonapi.PyCapsule_GetPointer.restype = ctypes.c_void_p
        capsule_name = ctypes.pythonapi.PyCapsule_GetName(pointer)
        raw_ptr = ctypes.pythonapi.PyCapsule_GetPointer(pointer, capsule_name)
        return int(raw_ptr) if raw_ptr else None
    except (ValueError, ctypes.ArgumentError):
        return None


def _sync_wayland_wl_surface_input_region(gdk_window, display, enabled: bool) -> bool:
    """Commit an empty or full wl_surface input region directly via libwayland-client."""
    if display is None or not _is_wayland_window(gdk_window, display):
        return False

    gdk_window_ptr = _get_gobject_pointer(gdk_window)
    display_ptr = _get_gobject_pointer(display)
    if not gdk_window_ptr or not display_ptr:
        return False

    gdk_lib_name = ctypes.util.find_library("gdk-3") or "libgdk-3.so.0"
    wl_lib_name = ctypes.util.find_library("wayland-client") or "libwayland-client.so.0"
    try:
        gdk_lib = ctypes.CDLL(gdk_lib_name)
        wl_lib = ctypes.CDLL(wl_lib_name)
    except OSError:
        return False

    if not all(
        hasattr(gdk_lib, sym)
        for sym in (
            "gdk_wayland_display_get_wl_compositor",
            "gdk_wayland_window_get_wl_surface",
        )
    ):
        return False
    if not all(
        hasattr(wl_lib, sym)
        for sym in (
            "wl_proxy_get_version",
            "wl_proxy_marshal_array_flags",
            "wl_region_interface",
        )
    ):
        return False

    gdk_lib.gdk_wayland_display_get_wl_compositor.argtypes = [ctypes.c_void_p]
    gdk_lib.gdk_wayland_display_get_wl_compositor.restype = ctypes.c_void_p
    gdk_lib.gdk_wayland_window_get_wl_surface.argtypes = [ctypes.c_void_p]
    gdk_lib.gdk_wayland_window_get_wl_surface.restype = ctypes.c_void_p

    wl_compositor = gdk_lib.gdk_wayland_display_get_wl_compositor(display_ptr)
    wl_surface = gdk_lib.gdk_wayland_window_get_wl_surface(gdk_window_ptr)
    if not wl_compositor or not wl_surface:
        return False

    class WlInterface(ctypes.Structure):
        _fields_ = [("name", ctypes.c_char_p), ("version", ctypes.c_int)]

    class WlArgument(ctypes.Union):
        _fields_ = [
            ("i", ctypes.c_int32),
            ("u", ctypes.c_uint32),
            ("s", ctypes.c_char_p),
            ("o", ctypes.c_void_p),
            ("n", ctypes.c_uint32),
        ]

    wl_lib.wl_proxy_get_version.argtypes = [ctypes.c_void_p]
    wl_lib.wl_proxy_get_version.restype = ctypes.c_uint32
    wl_lib.wl_proxy_marshal_array_flags.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(WlArgument),
    ]
    wl_lib.wl_proxy_marshal_array_flags.restype = ctypes.c_void_p

    region_proxy = None
    try:
        if enabled:
            wl_region_iface = WlInterface.in_dll(wl_lib, "wl_region_interface")
            create_args = (WlArgument * 1)()
            create_args[0].n = 0
            region_proxy = wl_lib.wl_proxy_marshal_array_flags(
                wl_compositor,
                1,  # wl_compositor::create_region
                ctypes.byref(wl_region_iface),
                wl_lib.wl_proxy_get_version(wl_compositor),
                0,
                create_args,
            )
            if not region_proxy:
                return False

        input_args = (WlArgument * 1)()
        input_args[0].o = region_proxy if enabled else None
        wl_lib.wl_proxy_marshal_array_flags(
            wl_surface,
            5,  # wl_surface::set_input_region
            None,
            wl_lib.wl_proxy_get_version(wl_surface),
            0,
            input_args,
        )
        wl_lib.wl_proxy_marshal_array_flags(
            wl_surface,
            6,  # wl_surface::commit
            None,
            wl_lib.wl_proxy_get_version(wl_surface),
            0,
            None,
        )
        return True
    finally:
        if region_proxy:
            wl_lib.wl_proxy_marshal_array_flags(
                region_proxy,
                0,  # wl_region::destroy
                None,
                wl_lib.wl_proxy_get_version(region_proxy),
                1,  # WL_MARSHAL_FLAG_DESTROY
                None,
            )


def _is_wayland_backend(
    gdk_backend: str | None = None,
    wayland_display: str | None = None,
    x11_display: str | None = None,
) -> bool:
    backend_env = os.environ.get("GDK_BACKEND", "") if gdk_backend is None else gdk_backend
    backends = [item.strip().lower() for item in backend_env.split(",") if item.strip()]
    if backends:
        return backends[0] == "wayland"
    w_disp = os.environ.get("WAYLAND_DISPLAY", "") if wayland_display is None else wayland_display
    d_disp = os.environ.get("DISPLAY", "") if x11_display is None else x11_display
    return bool(w_disp) and not bool(d_disp)


def _get_x11_vendor_release() -> int | None:
    library = ctypes.util.find_library("X11")
    if not library:
        return None
    try:
        x11 = ctypes.CDLL(library)
    except OSError:
        return None

    Display = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = Display
    x11.XVendorRelease.argtypes = [Display]
    x11.XVendorRelease.restype = ctypes.c_int
    x11.XCloseDisplay.argtypes = [Display]
    x11.XCloseDisplay.restype = ctypes.c_int

    display = x11.XOpenDisplay(None)
    if not display:
        return None
    try:
        return int(x11.XVendorRelease(display))
    finally:
        x11.XCloseDisplay(display)


def _detect_legacy_xwayland_pass_through_blocker(
    gdk_window,
    display,
    wayland_display: str | None = None,
    vendor_release_lookup=None,
) -> str | None:
    """Detect XWayland servers whose ShapeInput changes are ignored by Wayland compositors."""
    if wayland_display is None:
        wayland_display = os.environ.get("WAYLAND_DISPLAY", "")
    if not wayland_display or not _is_x11_window(gdk_window, display):
        return None

    lookup = vendor_release_lookup or _get_x11_vendor_release
    vendor_release = lookup()
    if vendor_release is not None and 0 < vendor_release < _XWAYLAND_INPUT_SHAPE_MIN_RELEASE:
        return (
            f"Pass-through cannot pass clicks through on XWayland (VendorRelease {vendor_release}). "
            "Relaunch with '--wayland' ('bash run.sh --wayland' or 'ai-interview-copilot --wayland'), "
            "or switch to an 'Ubuntu on Xorg' session."
        )
    return None


class _WindowDragState:
    def __init__(self) -> None:
        self.button: int = 1
        self.root_x: int = 0
        self.root_y: int = 0
        self.timestamp: int = 0


def _attach_gtk_drag_tracker(native_window, drag_state: _WindowDragState) -> list:
    """Record pointer button-press metadata on GTK widgets for Wayland begin_move_drag."""

    def on_button_press(_widget, event) -> bool:
        button = int(getattr(event, "button", 1))
        if button == 1:
            drag_state.button = button
            drag_state.root_x = int(round(getattr(event, "x_root", 0)))
            drag_state.root_y = int(round(getattr(event, "y_root", 0)))
            drag_state.timestamp = int(getattr(event, "time", 0))
        return False

    connected = []
    seen = set()
    for widget in _collect_gtk_widgets(native_window):
        if id(widget) in seen or not hasattr(widget, "connect"):
            continue
        seen.add(id(widget))
        widget.connect("button-press-event", on_button_press)
        connected.append(widget)
    return connected


_WAYLAND_DRAG_SCRIPT = """
(() => {
    if (window.__aicWaylandDragBound) {
        return;
    }
    window.__aicWaylandDragBound = true;
    const NON_DRAG_SELECTOR = [
        'button',
        'input',
        'select',
        'textarea',
        'kbd',
        'a',
        '.btn-win-ctrl',
        '.toolbar-opacity-control',
        '.quick-opacity-range',
        '.btn-action',
        '.hub-window-controls',
        '.session-end-control-group',
    ].join(', ');
    document.addEventListener('mousedown', (event) => {
        if (event.button !== 0 || !event.target || typeof event.target.closest !== 'function') {
            return;
        }
        if (!event.target.closest('.pywebview-drag') || event.target.closest(NON_DRAG_SELECTOR)) {
            return;
        }
        if (window.pywebview && window.pywebview.api && window.pywebview.api.start_window_drag) {
            window.pywebview.api.start_window_drag().catch(() => {});
        }
    });
})();
"""


def _install_wayland_drag_script(window) -> None:
    if window is not None and hasattr(window, "evaluate_js"):
        window.evaluate_js(_WAYLAND_DRAG_SCRIPT)


def _start_gtk_window_drag(native_window, drag_state: _WindowDragState, idle_add) -> bool:
    if drag_state.button != 1:
        return False

    def begin_drag():
        gdk_window = native_window.get_window() if hasattr(native_window, "get_window") else None
        display = gdk_window.get_display() if gdk_window and hasattr(gdk_window, "get_display") else None
        if _is_x11_window(gdk_window, display):
            return False
        if hasattr(native_window, "begin_move_drag"):
            native_window.begin_move_drag(
                drag_state.button,
                drag_state.root_x,
                drag_state.root_y,
                drag_state.timestamp,
            )
        return False

    idle_add(begin_drag)
    return True


def _get_wayland_wl_surface_pointer(gdk_window) -> int:
    """Return the native wl_surface pointer for a realized GdkWaylandWindow, or 0."""
    gdk_window_ptr = _get_gobject_pointer(gdk_window)
    if not gdk_window_ptr:
        return 0

    gdk_lib_name = ctypes.util.find_library("gdk-3") or "libgdk-3.so.0"
    try:
        gdk_lib = ctypes.CDLL(gdk_lib_name)
    except OSError:
        return 0

    get_wl_surface = getattr(gdk_lib, "gdk_wayland_window_get_wl_surface", None)
    if get_wl_surface is None:
        return 0
    get_wl_surface.argtypes = [ctypes.c_void_p]
    get_wl_surface.restype = ctypes.c_void_p
    return int(get_wl_surface(gdk_window_ptr) or 0)


def _collect_gdk_window_tree(gdk_window):
    """Collect a GdkWindow and all of its descendant child GdkWindows."""
    windows = []
    pending = [gdk_window]
    while pending:
        current = pending.pop()
        windows.append(current)
        if hasattr(current, "get_children"):
            pending.extend(current.get_children())
    return windows


def _collect_unique_wayland_surface_windows(windows, wl_surface_lookup=_get_wayland_wl_surface_pointer):
    """Return one representative GdkWindow for each distinct underlying Wayland wl_surface."""
    if not windows:
        return []

    unique_windows = []
    seen_surfaces = set()
    for window in windows:
        surface_id = getattr(window, "wl_surface_id", None)
        if surface_id is None:
            surface_id = wl_surface_lookup(window)
        if not surface_id:
            continue
        if surface_id not in seen_surfaces:
            seen_surfaces.add(surface_id)
            unique_windows.append(window)

    return unique_windows or [windows[0]]


def _is_gtk_window_visible(native_window) -> bool:
    """Return whether a GTK window is currently mapped/visible (True for test doubles)."""
    if hasattr(native_window, "get_mapped"):
        return bool(native_window.get_mapped())
    if hasattr(native_window, "get_visible"):
        return bool(native_window.get_visible())
    return True


def _cancel_wayland_pointer_repick(native_window, source_remove=None) -> None:
    """Cancel any pending Wayland pointer repick timer scheduled on native_window."""
    source_id = getattr(native_window, "_wayland_repick_source_id", None)
    if source_id is None:
        return
    setattr(native_window, "_wayland_repick_source_id", None)

    if source_remove is None:
        try:
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import GLib

            source_remove = GLib.source_remove
        except Exception:
            return

    try:
        source_remove(source_id)
    except Exception:
        pass


def _bounce_wayland_focus_window(native_window) -> bool:
    """Map a 1x1 transparent click-through toplevel briefly to force Mutter pointer repicking.

    Mutter 42.9 updates ``surface_actor->input_region`` on ``wl_surface::set_input_region`` +
    ``wl_surface::commit``, but does not invalidate Clutter's cached stage ``clear_area`` until
    focus changes or the pointer exits that region. Mapping and immediately destroying a 1x1
    transparent transient toplevel fires ``meta_display_update_focus_window`` ->
    ``clutter_stage_repick_device(FORCE)`` so clicks pass through immediately under the cursor.
    """
    if not hasattr(native_window, "get_screen"):
        return False

    try:
        import cairo
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gdk, GLib, Gtk
    except Exception:
        return False

    helper = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
    helper.set_decorated(False)
    helper.set_skip_taskbar_hint(True)
    helper.set_skip_pager_hint(True)
    helper.set_resizable(False)
    helper.set_default_size(1, 1)
    helper.set_size_request(1, 1)
    helper.set_accept_focus(True)
    helper.set_focus_on_map(True)
    helper.set_modal(False)
    helper.set_transient_for(native_window)
    helper.set_app_paintable(True)

    screen = native_window.get_screen()
    visual = screen.get_rgba_visual() if screen is not None else None
    if visual is not None:
        helper.set_visual(visual)
    else:
        helper.set_opacity(0.0)

    def on_draw(_widget, cr):
        cr.save()
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.restore()
        return True

    def on_realize(widget):
        empty_region = cairo.Region()
        if hasattr(widget, "input_shape_combine_region"):
            widget.input_shape_combine_region(empty_region)
        gdk_win = widget.get_window()
        if gdk_win is not None:
            if hasattr(gdk_win, "set_pass_through"):
                gdk_win.set_pass_through(True)
            if hasattr(gdk_win, "input_shape_combine_region"):
                gdk_win.input_shape_combine_region(empty_region, 0, 0)

    state = {"done": False, "timeout_id": None}

    def destroy_helper():
        if state["done"]:
            return False
        state["done"] = True
        timeout_id = state.pop("timeout_id", None)
        if timeout_id is not None:
            try:
                GLib.source_remove(timeout_id)
            except Exception:
                pass
        try:
            helper.destroy()
        except Exception:
            pass
        return False

    def on_focus_in(_widget, _event):
        GLib.idle_add(destroy_helper)
        return False

    helper.connect("draw", on_draw)
    helper.connect("realize", on_realize)
    helper.connect("focus-in-event", on_focus_in)
    state["timeout_id"] = GLib.timeout_add(150, destroy_helper)
    helper.show_all()
    return True


def _schedule_wayland_pointer_repick(
    native_window,
    display,
    sync_wayland,
    timeout_add=None,
    source_remove=None,
    focus_bounce=None,
    delay_ms: int = 50,
) -> None:
    """Schedule a short-delay Wayland input-region re-sync and Mutter pointer repick."""
    _cancel_wayland_pointer_repick(native_window, source_remove=source_remove)

    if timeout_add is None:
        try:
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import GLib

            timeout_add = GLib.timeout_add
        except Exception:
            return

    bounce = focus_bounce or _bounce_wayland_focus_window

    def run_repick():
        setattr(native_window, "_wayland_repick_source_id", None)
        if not _is_gtk_window_visible(native_window):
            return False
        gdk_window = native_window.get_window()
        if gdk_window is None:
            return False
        if hasattr(gdk_window, "get_pass_through") and not gdk_window.get_pass_through():
            return False

        for target_window in _collect_unique_wayland_surface_windows(_collect_gdk_window_tree(gdk_window)):
            sync_wayland(target_window, display, True)

        bounce(native_window)
        if display is not None and hasattr(display, "flush"):
            display.flush()
        return False

    source_id = timeout_add(delay_ms, run_repick)
    setattr(native_window, "_wayland_repick_source_id", source_id)


class _WaylandRaiseOnClickGuard:
    """Temporarily disable GNOME Mutter raise-on-click while Wayland click-through is active."""

    SCHEMA_ID = "org.gnome.desktop.wm.preferences"
    KEY_NAME = "raise-on-click"

    def __init__(self, settings_factory=None, sync_fn=None, marker_path=None) -> None:
        self._lock = threading.Lock()
        self._saved_raise_on_click: bool | None = None
        self._atexit_registered = False
        self._settings_factory = settings_factory
        self._sync_fn = sync_fn
        self._marker_path = marker_path or os.path.join(
            APP_DATA_DIR, "wayland_raise_on_click.state"
        )

    def _get_settings(self):
        if self._settings_factory is not None:
            return self._settings_factory()
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio

            source = Gio.SettingsSchemaSource.get_default()
            schema = source.lookup(self.SCHEMA_ID, True) if source is not None else None
            if schema is None or not schema.has_key(self.KEY_NAME):
                return None
            return Gio.Settings.new(self.SCHEMA_ID)
        except Exception:
            return None

    def _sync_settings(self, settings) -> None:
        if self._sync_fn is not None:
            self._sync_fn(settings)
            return
        if hasattr(settings, "sync"):
            settings.sync()
            return
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio

            Gio.Settings.sync()
        except Exception:
            pass

    def _write_marker(self) -> None:
        try:
            parent = os.path.dirname(self._marker_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self._marker_path, "w", encoding="utf-8") as handle:
                handle.write("restore_true\n")
        except Exception:
            pass

    def _clear_marker(self) -> None:
        try:
            if os.path.exists(self._marker_path):
                os.unlink(self._marker_path)
        except Exception:
            pass

    def suspend(self) -> bool:
        """Disable click-to-raise if currently enabled so underlying clicks don't bury the overlay."""
        with self._lock:
            if self._saved_raise_on_click is not None:
                return True
            settings = self._get_settings()
            if settings is None:
                return False
            try:
                if not settings.get_boolean(self.KEY_NAME):
                    return False
                self._write_marker()
                settings.set_boolean(self.KEY_NAME, False)
                self._sync_settings(settings)
                self._saved_raise_on_click = True
                if not self._atexit_registered:
                    import atexit

                    atexit.register(self.restore)
                    self._atexit_registered = True
                return True
            except Exception:
                self._clear_marker()
                self._saved_raise_on_click = None
                return False

    def restore(self) -> bool:
        """Restore GNOME Mutter raise-on-click back to its original enabled state."""
        with self._lock:
            if self._saved_raise_on_click is None:
                return False
            settings = self._get_settings()
            restored = False
            if settings is not None:
                try:
                    settings.set_boolean(self.KEY_NAME, True)
                    self._sync_settings(settings)
                    restored = True
                except Exception:
                    return False
            self._clear_marker()
            self._saved_raise_on_click = None
            return restored

    def recover_stale(self) -> bool:
        """Restore raise-on-click if a previous process crashed while click-through was active."""
        with self._lock:
            if not os.path.exists(self._marker_path):
                return False
            settings = self._get_settings()
            restored = False
            if settings is not None:
                try:
                    if not settings.get_boolean(self.KEY_NAME):
                        settings.set_boolean(self.KEY_NAME, True)
                        self._sync_settings(settings)
                    restored = True
                except Exception:
                    return False
            self._clear_marker()
            self._saved_raise_on_click = None
            return restored


_wayland_raise_on_click_guard = _WaylandRaiseOnClickGuard()


def _set_gtk_window_pass_through(
    native_window,
    enabled: bool,
    idle_add,
    timeout: float = 5.0,
    region_factory=None,
    xwayland_blocker_check=None,
    wayland_input_sync=None,
    wayland_repick=None,
    wayland_raise_guard=None,
) -> None:
    completed = threading.Event()
    cancelled = threading.Event()
    errors = []

    def build_region(empty: bool, width: int = 1, height: int = 1):
        if region_factory is not None:
            return region_factory(empty, width, height)
        import cairo

        if empty:
            return cairo.Region()
        return cairo.Region(cairo.RectangleInt(0, 0, max(1, int(width)), max(1, int(height))))

    def apply_shapes():
        gdk_window = native_window.get_window()
        if gdk_window is None:
            raise RuntimeError("The GTK window is not realized yet.")

        widget_region = build_region(True) if enabled else None
        for widget in _collect_gtk_widgets(native_window):
            has_window = widget.get_has_window() if hasattr(widget, "get_has_window") else True
            if has_window and hasattr(widget, "input_shape_combine_region"):
                widget.input_shape_combine_region(widget_region)

        windows = _collect_gdk_window_tree(gdk_window)

        for window in windows:
            if hasattr(window, "set_pass_through"):
                window.set_pass_through(enabled)
            if hasattr(window, "input_shape_combine_region"):
                # Gdk.Window.input_shape_combine_region disallows NULL in GIR (may_be_null=False).
                if enabled:
                    window_region = build_region(True)
                else:
                    width = window.get_width() if hasattr(window, "get_width") else 1
                    height = window.get_height() if hasattr(window, "get_height") else 1
                    window_region = build_region(False, width, height)
                window.input_shape_combine_region(window_region, 0, 0)

        if not enabled:
            for widget in _collect_gtk_widgets(native_window):
                has_window = widget.get_has_window() if hasattr(widget, "get_has_window") else True
                if has_window and hasattr(widget, "input_shape_combine_region"):
                    widget.input_shape_combine_region(None)

        if any(
            hasattr(window, "get_pass_through") and window.get_pass_through() != enabled
            for window in windows
        ):
            raise RuntimeError("GTK did not apply the requested click-through state to every window.")
        return windows

    def apply_pass_through():
        if cancelled.is_set():
            return False
        try:
            gdk_window = native_window.get_window()
            if gdk_window is None:
                raise RuntimeError("The GTK window is not realized yet.")

            display = gdk_window.get_display() if hasattr(gdk_window, "get_display") else None
            if enabled and display is not None and hasattr(display, "supports_input_shapes"):
                if not display.supports_input_shapes():
                    raise RuntimeError("This display server does not support click-through input shapes.")

            if enabled:
                blocker_check = xwayland_blocker_check or _detect_legacy_xwayland_pass_through_blocker
                blocker = blocker_check(gdk_window, display)
                if blocker:
                    raise RuntimeError(blocker)

            if hasattr(native_window, "set_accept_focus"):
                native_window.set_accept_focus(not enabled)

            # Mutter/XWayland caches the union of ShapeInput regions while an X11 window
            # stays mapped, so unmap and remap to shrink the active clickable area.
            was_visible = native_window.get_visible() if hasattr(native_window, "get_visible") else False
            if (
                enabled
                and was_visible
                and _is_x11_window(gdk_window, display)
                and hasattr(native_window, "hide")
                and hasattr(native_window, "show")
            ):
                saved_pos = native_window.get_position() if hasattr(native_window, "get_position") else None
                native_window.hide()
                if display is not None and hasattr(display, "sync"):
                    display.sync()
                apply_shapes()
                if saved_pos is not None and hasattr(native_window, "move"):
                    native_window.move(*saved_pos)
                native_window.show()
                if hasattr(native_window, "set_keep_above"):
                    native_window.set_keep_above(True)
                if hasattr(native_window, "set_skip_taskbar_hint"):
                    native_window.set_skip_taskbar_hint(True)
                if hasattr(native_window, "set_accept_focus"):
                    native_window.set_accept_focus(False)
                windows = apply_shapes()
            else:
                windows = apply_shapes()

            is_wayland = not _is_x11_window(gdk_window, display)
            wayland_targets = []
            guard = wayland_raise_guard or (
                _wayland_raise_on_click_guard if _get_gobject_pointer(gdk_window) else None
            )
            if is_wayland:
                _cancel_wayland_pointer_repick(native_window)
                if not enabled and guard is not None:
                    guard.restore()
                sync_wayland = wayland_input_sync or _sync_wayland_wl_surface_input_region
                wayland_targets = _collect_unique_wayland_surface_windows(windows)
                sync_results = [bool(sync_wayland(target, display, enabled)) for target in wayland_targets]
                is_visible = _is_gtk_window_visible(native_window)
                requires_sync = wayland_input_sync is not None or any(
                    _get_gobject_pointer(target) for target in wayland_targets
                )
                if is_visible and requires_sync and not all(sync_results):
                    raise RuntimeError("Failed to synchronize Wayland wl_surface input region.")
                if enabled and is_visible and guard is not None:
                    guard.suspend()
                if hasattr(gdk_window, "invalidate_rect"):
                    gdk_window.invalidate_rect(None, True)

            if hasattr(native_window, "queue_draw"):
                native_window.queue_draw()
            if display is not None and hasattr(display, "flush"):
                display.flush()

            if is_wayland and enabled and _is_gtk_window_visible(native_window):
                if wayland_repick is not None or _get_gobject_pointer(gdk_window):
                    repick = wayland_repick or _schedule_wayland_pointer_repick
                    repick(native_window, display, sync_wayland)
        except Exception as exc:
            errors.append(exc)
        finally:
            completed.set()
        return False

    idle_add(apply_pass_through)
    if not completed.wait(timeout):
        cancelled.set()
        raise RuntimeError("Timed out while applying GTK click-through.")
    if errors:
        raise RuntimeError(f"Could not update GTK click-through: {errors[0]}") from errors[0]


class _WindowVisibilityState:
    def __init__(self) -> None:
        self.hidden: bool = False


def _send_x11_activation_request(window_id: int) -> bool:
    library = ctypes.util.find_library("X11")
    if not library:
        logger.warning("Cannot activate Copilot window: libX11 was not found.")
        return False

    try:
        x11 = ctypes.CDLL(library)
    except OSError as exc:
        logger.warning("Cannot load libX11 to activate Copilot window: %s", exc)
        return False

    Display = ctypes.c_void_p
    Window = ctypes.c_ulong
    Atom = ctypes.c_ulong

    class ClientMessageData(ctypes.Union):
        _fields_ = [
            ("b", ctypes.c_char * 20),
            ("s", ctypes.c_short * 10),
            ("l", ctypes.c_long * 5),
        ]

    class ClientMessageEvent(ctypes.Structure):
        _fields_ = [
            ("type", ctypes.c_int),
            ("serial", ctypes.c_ulong),
            ("send_event", ctypes.c_int),
            ("display", Display),
            ("window", Window),
            ("message_type", Atom),
            ("format", ctypes.c_int),
            ("data", ClientMessageData),
        ]

    class XEvent(ctypes.Union):
        _fields_ = [
            ("type", ctypes.c_int),
            ("xclient", ClientMessageEvent),
            ("pad", ctypes.c_long * 24),
        ]

    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = Display
    x11.XDefaultRootWindow.argtypes = [Display]
    x11.XDefaultRootWindow.restype = Window
    x11.XInternAtom.argtypes = [Display, ctypes.c_char_p, ctypes.c_int]
    x11.XInternAtom.restype = Atom
    x11.XSendEvent.argtypes = [
        Display,
        Window,
        ctypes.c_int,
        ctypes.c_long,
        ctypes.POINTER(XEvent),
    ]
    x11.XSendEvent.restype = ctypes.c_int
    x11.XFlush.argtypes = [Display]
    x11.XCloseDisplay.argtypes = [Display]

    display = x11.XOpenDisplay(None)
    if not display:
        logger.warning("Cannot connect to X11 to activate Copilot window.")
        return False

    try:
        event = XEvent()
        event.xclient.type = 33  # ClientMessage
        event.xclient.send_event = 1
        event.xclient.display = display
        event.xclient.window = window_id
        event.xclient.message_type = x11.XInternAtom(
            display, b"_NET_ACTIVE_WINDOW", 0
        )
        event.xclient.format = 32
        event.xclient.data.l[0] = 2  # EWMH pager-style activation request.
        root = x11.XDefaultRootWindow(display)
        sent = x11.XSendEvent(
            display,
            root,
            0,
            (1 << 19) | (1 << 20),
            ctypes.byref(event),
        )
        x11.XFlush(display)
        if not sent:
            logger.warning("The X11 window manager rejected Copilot activation.")
        return bool(sent)
    finally:
        x11.XCloseDisplay(display)


def _activate_x11_window(native_window) -> bool:
    gdk_window = native_window.get_window()
    display = gdk_window.get_display() if gdk_window and hasattr(gdk_window, "get_display") else None
    if not gdk_window or not _is_x11_window(gdk_window, display):
        return False

    try:
        import gi

        gi.require_version("GdkX11", "3.0")
        from gi.repository import GdkX11

        window_id = GdkX11.X11Window.get_xid(gdk_window)
    except (ImportError, TypeError, ValueError):
        return False

    return _send_x11_activation_request(window_id)


def _toggle_gtk_window_visibility(
    native_window,
    iconified_state,
    idle_add,
    visibility_state,
    activate_window=_activate_x11_window,
) -> None:
    def toggle():
        gdk_window = native_window.get_window()
        is_minimized = bool(gdk_window and gdk_window.get_state() & iconified_state)
        should_show = (
            visibility_state.hidden
            or not native_window.get_visible()
            or is_minimized
        )
        if should_show:
            native_window.show()
            native_window.deiconify()
            native_window.present()
            activate_window(native_window)
            visibility_state.hidden = False
        else:
            native_window.hide()
            visibility_state.hidden = True
        return False

    idle_add(toggle)


def _prepare_linux_gtk_environment(vendor_release_lookup=None) -> None:
    if not sys.platform.startswith("linux"):
        return

    # Avoid loading GTK schemas and modules bundled by a Snap-hosted editor.
    snap_code_roots = (
        os.path.realpath(os.path.join(os.path.expanduser("~"), "snap", "code")),
        os.path.realpath("/snap/code"),
    )

    def is_snap_code_path(path: str) -> bool:
        if not path:
            return False
        resolved = os.path.realpath(path)
        return any(
            resolved == root or os.path.commonpath((root, resolved)) == root
            for root in snap_code_roots
        )

    schema_dir = os.environ.get("GSETTINGS_SCHEMA_DIR", "")
    if is_snap_code_path(schema_dir):
        system_schema_dir = "/usr/share/glib-2.0/schemas"
        if not os.path.isdir(system_schema_dir):
            raise RuntimeError(f"Host GSettings schemas were not found in {system_schema_dir}.")
        os.environ["GSETTINGS_SCHEMA_DIR"] = system_schema_dir

    gtk_path_variables = (
        "GIO_MODULE_DIR",
        "GIO_EXTRA_MODULES",
        "GTK_EXE_PREFIX",
        "GTK_PATH",
        "GTK_DATA_PREFIX",
        "GDK_PIXBUF_MODULEDIR",
        "GDK_PIXBUF_MODULE_FILE",
        "GTK_IM_MODULE_FILE",
    )
    for variable in gtk_path_variables:
        value = os.environ.get(variable)
        if not value:
            continue
        entries = value.split(os.pathsep)
        host_entries = [entry for entry in entries if not is_snap_code_path(entry)]
        if len(host_entries) != len(entries):
            if host_entries:
                os.environ[variable] = os.pathsep.join(host_entries)
            else:
                os.environ.pop(variable, None)

    # Use native Wayland automatically on Wayland sessions with older XWayland
    # (< 23.2, e.g. Ubuntu 22.04) because Mutter ignores XShape ShapeInput from
    # XWayland, so click-through works out of the box without extra CLI flags.
    if os.environ.get("WAYLAND_DISPLAY"):
        backends = [item.strip().lower() for item in os.environ.get("GDK_BACKEND", "").split(",") if item.strip()]
        if not backends:
            if os.environ.get("DISPLAY"):
                lookup = vendor_release_lookup or _get_x11_vendor_release
                vendor_release = lookup()
                if vendor_release is not None and 0 < vendor_release < _XWAYLAND_INPUT_SHAPE_MIN_RELEASE:
                    os.environ["GDK_BACKEND"] = "wayland,x11"
                else:
                    os.environ["GDK_BACKEND"] = "x11,wayland"
            else:
                os.environ["GDK_BACKEND"] = "wayland,x11"


def start_desktop_window(dashboard_url: str, host: str, port: int, listener_socket: socket.socket):
    _prepare_linux_gtk_environment()

    try:
        import webview
    except ImportError as exc:
        listener_socket.close()
        raise RuntimeError(
            "Desktop window support is missing. Install dependencies with "
            "'pip install -r requirements.txt' and try again.\n"
            "On Linux also install: sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-webkit2-4.0"
        ) from exc

    config = uvicorn.Config(
        "server:app",
        host=host,
        port=port,
        reload=False,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    server_thread = threading.Thread(
        target=server.run,
        args=([listener_socket],),
        name="interview-tool-server",
        daemon=True,
    )
    server_thread.start()

    startup_deadline = time.monotonic() + 30
    while not server.started and server_thread.is_alive():
        if time.monotonic() >= startup_deadline:
            server.should_exit = True
            server_thread.join(timeout=5)
            raise RuntimeError("The local web server did not start within 30 seconds.")
        time.sleep(0.1)

    if not server.started:
        raise RuntimeError("The local web server stopped before it finished starting.")

    app_title = os.getenv("APP_NAME", "Bluetooth Driver").strip() or "Bluetooth Driver"

    class DesktopApi:
        def __init__(self):
            self._window = None
            self._visibility_state = _WindowVisibilityState()
            self._drag_state = _WindowDragState()
            # Default alpha matching default background opacity (61% = ~155 alpha)
            self.current_alpha = 155
            self.click_through = False
            self._click_through_timer = None
            self._click_through_lock = threading.Lock()

        def minimize(self):
            self.toggle_visibility()

        def start_window_drag(self):
            if not self._window or not self._window.native or not _is_wayland_backend():
                return False

            import gi

            gi.require_version("Gtk", "3.0")
            from gi.repository import GLib

            return _start_gtk_window_drag(
                self._window.native,
                self._drag_state,
                GLib.idle_add,
            )

        def toggle_visibility(self):
            if not self._window or not self._window.native:
                raise RuntimeError("The GTK desktop window is not available.")

            import gi

            gi.require_version("Gtk", "3.0")
            gi.require_version("Gdk", "3.0")
            from gi.repository import Gdk, GLib

            _toggle_gtk_window_visibility(
                self._window.native,
                Gdk.WindowState.ICONIFIED,
                GLib.idle_add,
                self._visibility_state,
            )
            return True

        def close(self):
            if self._click_through_timer:
                self._click_through_timer.cancel()
                self._click_through_timer = None
            _wayland_raise_on_click_guard.restore()
            if self._window:
                self._window.destroy()

        def _apply_window_opacity(self):
            if not self._window or not self._window.native:
                return
            try:
                import gi

                gi.require_version("Gtk", "3.0")
                from gi.repository import GLib

                GLib.idle_add(self._window.native.set_opacity, self.current_alpha / 255.0)
            except Exception as e:
                print(f"Error applying window opacity: {e}")

        def set_opacity(self, alpha):
            try:
                val = max(40, min(255, int(alpha)))
                self.current_alpha = val
                self._apply_window_opacity()
                return self.current_alpha
            except Exception as e:
                print(f"Error setting opacity: {e}")
                return self.current_alpha

        def adjust_opacity(self, delta):
            return self.set_opacity(self.current_alpha + int(delta))

        def get_opacity(self):
            return self.current_alpha

        def _apply_click_through(self, enabled: bool):
            if not self._window or not self._window.native:
                raise RuntimeError("The GTK desktop window is not available.")

            import gi

            gi.require_version("Gtk", "3.0")
            gi.require_version("Gdk", "3.0")
            from gi.repository import GLib

            _set_gtk_window_pass_through(
                self._window.native,
                enabled,
                GLib.idle_add,
            )

        def toggle_click_through(self):
            with self._click_through_lock:
                requested_state = not self.click_through
                self._apply_click_through(requested_state)
                self.click_through = requested_state
                if self._click_through_timer:
                    self._click_through_timer.cancel()
                    self._click_through_timer = None
                if self.click_through:
                    self._click_through_timer = threading.Timer(30.0, self._auto_disable_click_through)
                    self._click_through_timer.daemon = True
                    self._click_through_timer.start()
                return self.click_through

        def disable_click_through(self):
            with self._click_through_lock:
                if not self.click_through:
                    return False
                self._apply_click_through(False)
                self.click_through = False
                if self._click_through_timer:
                    self._click_through_timer.cancel()
                    self._click_through_timer = None
            if self._window:
                try:
                    self._window.evaluate_js(
                        "document.querySelectorAll('.btn-click-through').forEach(b => b.classList.remove('active'));"
                        "if (typeof showStealthToast === 'function') showStealthToast('Click-Through: Off (Normal clicks)');"
                    )
                except Exception as exc:
                    print(f"Could not update click-through button state: {exc}")
            return False

        def _auto_disable_click_through(self):
            """Safety: automatically disable click-through after timeout to prevent lockout."""
            disabled = False
            with self._click_through_lock:
                if self.click_through:
                    try:
                        self._apply_click_through(False)
                        self.click_through = False
                        self._click_through_timer = None
                        disabled = True
                    except Exception as e:
                        print(f"Error auto-disabling click-through: {e}")
            if disabled:
                if self._window:
                    try:
                        self._window.evaluate_js(
                            "document.querySelectorAll('.btn-click-through').forEach(b => b.classList.remove('active'));"
                            "if (typeof showStealthToast === 'function') showStealthToast('Click-Through auto-disabled (30s safety)');"
                        )
                    except Exception as exc:
                        print(f"Could not update click-through button state: {exc}")
                print("🛡️ Click-through auto-disabled after 30s safety timeout.")

        def resize_window(self, width: int, height: int):
            try:
                if self._window:
                    w = max(640, min(1920, int(width)))
                    h = max(360, min(1200, int(height)))
                    # pywebview marshals resize calls to the GUI thread. Apply
                    # each preset in one call so rapid intermediate updates do
                    # not block or overwhelm the native window message loop.
                    self._window.resize(w, h)
                    if self.click_through:
                        self._apply_click_through(True)
                    return {"width": w, "height": h}
            except Exception as e:
                print(f"Error resizing window: {e}")
            return None

        def resize_window_from_corner(self, width: int, height: int, corner: str):
            try:
                if not self._window:
                    return None
                from webview.window import FixPoint

                anchors = {
                    "nw": FixPoint.SOUTH | FixPoint.EAST,
                    "ne": FixPoint.SOUTH | FixPoint.WEST,
                    "sw": FixPoint.NORTH | FixPoint.EAST,
                    "se": FixPoint.NORTH | FixPoint.WEST,
                    "n": FixPoint.SOUTH | FixPoint.WEST,
                    "s": FixPoint.NORTH | FixPoint.WEST,
                    "w": FixPoint.NORTH | FixPoint.EAST,
                    "e": FixPoint.NORTH | FixPoint.WEST,
                }
                anchor = anchors.get(str(corner).lower())
                if anchor is None:
                    return None

                w = max(640, min(1920, int(width)))
                h = max(360, min(1200, int(height)))
                self._window.resize(w, h, fix_point=anchor)
                if self.click_through:
                    self._apply_click_through(True)
                return {"width": w, "height": h}
            except Exception as e:
                print(f"Error resizing window from corner: {e}")
                return None

        def cycle_size(self):
            try:
                if self._window:
                    presets = [
                        {"name": "Normal", "width": 800, "height": 460},
                        {"name": "Large", "width": 960, "height": 550},
                        {"name": "Compact", "width": 700, "height": 400},
                    ]
                    current_w = self._window.width
                    if current_w < 750:
                        next_p = presets[0]
                    elif current_w < 880:
                        next_p = presets[1]
                    else:
                        next_p = presets[2]

                    self.resize_window(next_p["width"], next_p["height"])
                    return next_p
            except Exception as e:
                print(f"Error cycling size: {e}")
            return None

    desktop_api = DesktopApi()

    from core.state import hotkey_manager

    hotkey_manager.on_toggle_visibility = desktop_api.toggle_visibility
    hotkey_manager.on_disable_click_through = desktop_api.disable_click_through

    toggle_ipc = None

    is_wayland = _is_wayland_backend()
    if is_wayland:
        _wayland_raise_on_click_guard.recover_stale()

    def on_gui_ready():
        nonlocal toggle_ipc
        """Called safely once pywebview's native message loop has initialized."""
        try:
            if hasattr(desktop_api._window, 'events') and hasattr(desktop_api._window.events, 'loaded'):
                desktop_api._window.events.loaded.wait(timeout=10)
            elif hasattr(desktop_api._window, 'events') and hasattr(desktop_api._window.events, 'shown'):
                desktop_api._window.events.shown.wait(timeout=10)
            time.sleep(0.3)
            toggle_ipc = WindowToggleIpc(
                desktop_api.toggle_visibility,
                desktop_api.disable_click_through,
            )
            if is_wayland:
                print(
                    "🪟 Native Wayland GTK backend enabled "
                    "(click-through works; window stacking follows Wayland compositor policy)."
                )
            print(f"✅ Desktop window ready: {app_title}")
        except Exception as e:
            print(f"Error in on_gui_ready: {e}")

    try:
        window = webview.create_window(
            app_title,
            dashboard_url,
            width=800,
            height=600,
            min_size=(640, 360),
            resizable=True,
            frameless=True,
            transparent=True,
            easy_drag=not is_wayland,
            on_top=True,
            background_color="#000000",
            js_api=desktop_api,
        )
        desktop_api._window = window

        def configure_gtk_window(window):
            if not window.native:
                raise RuntimeError("The GTK desktop window is not available before showing.")
            window.native.set_skip_taskbar_hint(True)
            if is_wayland:
                _attach_gtk_drag_tracker(window.native, desktop_api._drag_state)

                def on_gtk_window_mapped(_widget, _event=None):
                    if not desktop_api.click_through:
                        return False
                    import gi

                    gi.require_version("GLib", "2.0")
                    from gi.repository import GLib

                    def resync_after_map():
                        if desktop_api.click_through and window.native:
                            try:
                                _set_gtk_window_pass_through(
                                    window.native,
                                    True,
                                    lambda cb: cb(),
                                )
                            except Exception as exc:
                                print(f"Could not restore click-through after remap: {exc}")
                        return False

                    GLib.idle_add(resync_after_map)
                    return False

                window.native.connect("map-event", on_gtk_window_mapped)
                window.native.connect(
                    "unmap-event",
                    lambda *_args: (_wayland_raise_on_click_guard.restore(), False)[1],
                )

        window.events.before_show += configure_gtk_window
        if is_wayland and hasattr(window.events, "loaded"):
            window.events.loaded += _install_wayland_drag_script

        webview.start(on_gui_ready, gui="gtk")
    finally:
        if is_wayland:
            _wayland_raise_on_click_guard.restore()
        if toggle_ipc:
            toggle_ipc.close()
        server.should_exit = True
        server_thread.join(timeout=10)
        if server_thread.is_alive():
            print("Warning: the local web server did not shut down within 10 seconds.")


def acquire_single_instance_lock(app_title: str):
    """Ensure only one instance runs at a time (Linux: file-lock based)."""
    import fcntl
    _xdg = os.getenv("XDG_DATA_HOME", os.path.join(os.path.expanduser("~"), ".local", "share"))
    lock_dir = os.path.join(_xdg, "InterviewTool")
    os.makedirs(lock_dir, exist_ok=True)
    lock_path = os.path.join(lock_dir, "instance.lock")
    try:
        lock_file = open(lock_path, "w")
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock_file  # Keep file open to hold lock
    except (IOError, OSError):
        print(f"Another instance of {app_title} is already running.")
        sys.exit(0)


def main():
    if not sys.platform.startswith("linux"):
        raise SystemExit("AI Interview Copilot is supported on Linux only.")

    parser = argparse.ArgumentParser(description="AI Interview Copilot")
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Open the dashboard in the default browser instead of a desktop window.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Keep the console window visible for debug logs.",
    )
    backend_group = parser.add_mutually_exclusive_group()
    backend_group.add_argument(
        "--wayland",
        action="store_true",
        help="Force the native Wayland GTK backend.",
    )
    backend_group.add_argument(
        "--x11",
        action="store_true",
        help="Force the X11/XWayland GTK backend.",
    )
    parser.add_argument(
        "--overlay",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--toggle-window",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--disable-click-through",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args()

    if args.toggle_window:
        send_toggle_request()
        return
    if args.disable_click_through:
        send_disable_click_through_request()
        return

    if args.debug:
        os.environ["DEBUG_CONSOLE"] = "1"
    if args.wayland:
        os.environ["GDK_BACKEND"] = "wayland"
    elif args.x11:
        os.environ["GDK_BACKEND"] = "x11"

    if args.overlay:
        from desktop_overlay import StealthDesktopOverlay

        StealthDesktopOverlay().run()
        return

    app_title = os.getenv("APP_NAME", "Bluetooth Driver").strip() or "Bluetooth Driver"
    instance_lock = acquire_single_instance_lock(app_title)

    host = os.getenv("HOST", "0.0.0.0")
    configured_port_value = os.getenv("PORT", "").strip()
    try:
        configured_port = int(configured_port_value) if configured_port_value else None
    except ValueError:
        configured_port = None
    listener_socket = bind_server_socket(host, configured_port)
    port = listener_socket.getsockname()[1]
    os.environ["PORT"] = str(port)
    # Use the Linux XDG data directory.
    _xdg = os.getenv("XDG_DATA_HOME", os.path.join(os.path.expanduser("~"), ".local", "share"))
    app_data_dir = os.path.join(_xdg, "InterviewTool")
    os.makedirs(app_data_dir, exist_ok=True)
    with open(os.path.join(app_data_dir, "server_port.txt"), "w", encoding="ascii") as port_file:
        port_file.write(str(port))

    # Generate or load pairing token for local network protection
    import secrets
    pairing_token = os.getenv("PAIRING_TOKEN", "").strip() or secrets.token_hex(16)
    os.environ["PAIRING_TOKEN"] = pairing_token

    dashboard_url = f"http://localhost:{port}/?token={pairing_token}"

    port_file_path = os.path.join(app_data_dir, "server_port.txt")
    try:
        if args.browser:
            webbrowser.open(dashboard_url)
            config = uvicorn.Config("server:app", host=host, port=port, reload=False, log_level="warning", access_log=False)
            uvicorn.Server(config).run(sockets=[listener_socket])
        else:
            start_desktop_window(dashboard_url, host, port, listener_socket)
    finally:
        if instance_lock:
            try:
                import fcntl
                fcntl.flock(instance_lock, fcntl.LOCK_UN)
                instance_lock.close()
            except Exception:
                pass
        listener_socket.close()
        try:
            with open(port_file_path, "r", encoding="ascii") as port_file:
                if port_file.read().strip() == str(port):
                    os.remove(port_file_path)
        except OSError:
            pass


if __name__ == "__main__":
    main()
