import base64
import faulthandler
import fcntl
import html
import importlib
import json
import logging
import os
import re
import sys
import threading
from html.parser import HTMLParser
from logging.handlers import RotatingFileHandler
from urllib.parse import urlsplit


def _configure_logging():
    """Persist diagnostics for windowed macOS builds, which have no console."""
    logger = logging.getLogger("clippy")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if sys.platform == "darwin":
        log_dir = os.path.expanduser("~/Library/Logs/Clippy")
    else:
        log_dir = os.path.join(os.path.expanduser("~"), ".clippy", "logs")
    log_path = os.path.join(log_dir, "Clippy.log")

    if not logger.handlers:
        try:
            os.makedirs(log_dir, exist_ok=True)
            handler = RotatingFileHandler(
                log_path,
                maxBytes=1_000_000,
                backupCount=3,
                encoding="utf-8",
            )
        except OSError:
            logger.addHandler(logging.NullHandler())
            return None

        handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(threadName)s: %(message)s"
        ))
        logger.addHandler(handler)

    return log_path


LOGGER = logging.getLogger("clippy")
LOG_FILE_PATH = _configure_logging()
_FATAL_LOG_STREAM = None
if LOG_FILE_PATH is not None:
    try:
        _FATAL_LOG_STREAM = open(LOG_FILE_PATH, "a", encoding="utf-8")
        faulthandler.enable(file=_FATAL_LOG_STREAM, all_threads=True)
    except (OSError, RuntimeError, ValueError):
        _FATAL_LOG_STREAM = None
        LOGGER.exception("Could not enable fatal-error traceback logging")

LOGGER.info(
    "Process starting: platform=%s executable=%s cwd=%s log=%s",
    sys.platform, sys.executable, os.getcwd(), LOG_FILE_PATH,
)


def _log_uncaught_exception(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        if sys.__excepthook__ is not None:
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    LOGGER.critical(
        "Uncaught exception on the main thread",
        exc_info=(exc_type, exc_value, exc_traceback),
    )


def _log_uncaught_thread_exception(args):
    LOGGER.critical(
        "Uncaught exception in thread %s",
        args.thread.name,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


sys.excepthook = _log_uncaught_exception
if hasattr(threading, "excepthook"):
    threading.excepthook = _log_uncaught_thread_exception

# Import PySide6 first and neutralize its "__feature__" auto-detection hook
# *before* anything else is imported. That hook wraps every subsequent
# import to run inspect.getsource() on the freshly-loaded module, which
# crashes inside PyInstaller-frozen builds the moment it reaches pynput's
# import chain (AttributeError: '_SixMetaPathImporter' object has no
# attribute '_path'). This app never uses PySide6's __feature__ system
# (true_property / snake_case), so disabling the auto-detection is safe.
import PySide6.QtCore  # noqa: F401  (bootstraps shiboken's support machinery)
try:
    import shibokensupport.feature as _shiboken_feature
    _shiboken_feature._mod_uses_pyside = lambda mod: False
except ImportError:
    pass

from pynput import keyboard
from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QIODevice,
    QMimeData,
    QObject,
    QPoint,
    QRectF,
    QSettings,
    QThread,
    QTimer,
    QUrl,
    Qt,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QCursor, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

# Where pinned clipboard items are persisted, so they survive a full app quit.
APP_SUPPORT_DIR = os.path.expanduser("~/Library/Application Support/Clippy")
PINNED_STORE_PATH = os.path.join(APP_SUPPORT_DIR, "pinned.json")

SETTINGS = QSettings("ClippyApp", "Clippy")
DEFAULT_HOTKEY = "<cmd>+<shift>+v"

# Common macOS/system and application shortcuts that can interfere with Clippy.
# Conflicts vary by app and user configuration, so this list is advisory, not exhaustive.
STANDARD_SHORTCUT_WARNINGS = {
    frozenset({"cmd", "w"}): "Cmd + W usually closes the active window.",
    frozenset({"cmd", "shift", "w"}): "Cmd + Shift + W often closes all windows in the active app.",
    frozenset({"cmd", "q"}): "Cmd + Q usually quits the active app.",
    frozenset({"cmd", "shift", "q"}): "Cmd + Shift + Q can log out of macOS.",
    frozenset({"cmd", "h"}): "Cmd + H hides the active app.",
    frozenset({"cmd", "m"}): "Cmd + M minimizes the active window.",
    frozenset({"cmd", " "}): "Cmd + Space is commonly assigned to Spotlight.",
    frozenset({"cmd", "shift", "3"}): "Cmd + Shift + 3 takes a screenshot on macOS.",
    frozenset({"cmd", "shift", "4"}): "Cmd + Shift + 4 starts a screenshot selection.",
    frozenset({"cmd", "shift", "5"}): "Cmd + Shift + 5 opens screenshot controls.",
    frozenset({"cmd", "ctrl", "q"}): "Control + Cmd + Q locks the macOS screen.",
    frozenset({"cmd", "shift", "s"}): "Cmd + Shift + S is commonly used for Save As.",
    frozenset({"cmd", "shift", "g"}): "Cmd + Shift + G opens Go to Folder in Finder.",
}

# Pasteboard types apps use (by convention: https://nspasteboard.org) to mark
# a copy as private - password managers being the main example. Respecting
# them means Clippy simply never records that particular copy.
PRIVATE_MARKER_TYPES = (
    "org.nspasteboard.ConcealedType",
    "org.nspasteboard.TransientType",
    "org.nspasteboard.AutoGeneratedType",
)

# --- Lightweight content sniffing, used to choose a preview style ----------
HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
RGB_COLOR_RE = re.compile(r"^rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*(?:,\s*[\d.]+\s*)?\)$", re.IGNORECASE)
HSL_COLOR_RE = re.compile(r"^hsla?\(\s*\d{1,3}\s*,\s*\d{1,3}%\s*,\s*\d{1,3}%\s*(?:,\s*[\d.]+\s*)?\)$", re.IGNORECASE)
URL_RE = re.compile(r"^(https?://|www\.)\S+$", re.IGNORECASE)
TITLE_TAG_RE = re.compile(rb"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
IMAGE_FILE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
DEFAULT_SCREENSHOT_FOLDER = os.path.expanduser("~/Desktop")

CODE_HINTS = (
    "def ", "class ", "function", "=>", "import ", "#include", "console.log(",
    "public static", "SELECT ", "</", "{", "};", "print(", "return ",
)


class FaviconLinkParser(HTMLParser):
    """Choose the largest declared site icon from an HTML document."""

    ICON_RELS = {"icon", "apple-touch-icon", "apple-touch-icon-precomposed"}

    def __init__(self):
        super().__init__()
        self.candidates = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "link":
            return

        attributes = {name.lower(): value or "" for name, value in attrs if name}
        rels = set(attributes.get("rel", "").lower().split())
        href = attributes.get("href", "").strip()
        if not href or not rels.intersection(self.ICON_RELS):
            return

        size_score = 0
        for size in attributes.get("sizes", "").lower().split():
            if size == "any":
                size_score = max(size_score, 1_000_000)
                continue
            match = re.fullmatch(r"(\d+)[x×](\d+)", size)
            if match:
                width, height = (min(int(value), 1024) for value in match.groups())
                size_score = max(size_score, width * height)

        rel_score = 1 if "icon" in rels else 0
        self.candidates.append((size_score, rel_score, href))

    def best_href(self):
        if not self.candidates:
            return None
        return max(self.candidates, key=lambda entry: entry[:2])[2]


def classify_text(text: str) -> str:
    """Very lightweight heuristic used only to pick a preview style - not exact."""
    stripped = text.strip()
    if HEX_COLOR_RE.match(stripped) or RGB_COLOR_RE.match(stripped) or HSL_COLOR_RE.match(stripped):
        return "color"
    if URL_RE.match(stripped) and " " not in stripped:
        return "url"
    if len(stripped) <= 4000 and (stripped.count("\n") >= 2 or any(hint in text for hint in CODE_HINTS)):
        return "code"
    return "text"


# Enforce single instance execution using a lock file
lock_file = "/tmp/Clippy.lock"
try:
    lock_file_fd = open(lock_file, "w")
    fcntl.lockf(lock_file_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except (IOError, OSError):
    LOGGER.info("Another Clippy process holds the single-instance lock; exiting.")
    sys.exit(0)
LOGGER.info("Single-instance lock acquired: %s", lock_file)

# Hide application icon from the macOS Dock (Agent Application mode)
if sys.platform == "darwin":
    try:
        appkit = importlib.import_module("AppKit")
        ns_app = getattr(appkit, "NSApplication")
        ns_policy = getattr(appkit, "NSApplicationActivationPolicyAccessory")
        app_native = ns_app.sharedApplication()
        app_native.setActivationPolicy_(ns_policy)
    except (ImportError, AttributeError):
        pass


class HotkeySignal(QObject):
    """Signal emitter for thread-safe UI interactions from pynput listener."""
    triggered = Signal()


class HotkeyListenerThread(QThread):
    """Listen for the configured shortcut, activating on its final key."""

    MODIFIER_NAMES = {
        "cmd", "cmd_l", "cmd_r", "ctrl", "ctrl_l", "ctrl_r",
        "alt", "alt_l", "alt_r", "alt_gr", "shift", "shift_l", "shift_r",
    }
    MODIFIER_ALIASES = {
        "cmd_l": "cmd", "cmd_r": "cmd",
        "ctrl_l": "ctrl", "ctrl_r": "ctrl",
        "alt_l": "alt", "alt_r": "alt", "alt_gr": "alt",
        "shift_l": "shift", "shift_r": "shift",
    }
    LISTENER_RETRY_SECONDS = 2

    def __init__(self, hk_signal, hotkey):
        super().__init__()
        self.signal = hk_signal
        self.listener = None
        self.hotkey_state = None
        self.hotkey = None
        self._parsed_keys = ()
        self.trigger_keys = set()
        self.required_modifiers = set()
        self._active_key = None
        self._state_lock = threading.RLock()
        self._stop_requested = threading.Event()
        # The hotkey press callback runs before pynput's Darwin intercept in the
        # same event-tap callback. Use that shared decision to suppress exactly
        # the final key event that completed the chord.
        self._active_darwin_keycode = None
        self._pending_darwin_keydowns = set()
        self._suppressed_darwin_keycodes = set()
        self._quartz = None
        self._reported_untrusted = False
        self.set_hotkey(hotkey)

    @staticmethod
    def _key_name(key):
        """Return a lowercase name for a parsed pynput key."""
        name = getattr(key, "name", None)
        if name is not None:
            return str(name).lower()

        char = getattr(key, "char", None)
        return str(char).lower() if char is not None else str(key).lower()

    @classmethod
    def _normalized_modifier_name(cls, key):
        name = cls._key_name(key)
        return cls.MODIFIER_ALIASES.get(name, name)

    @classmethod
    def _is_caps_lock(cls, key):
        """Identify Caps Lock reliably across pynput's platform key types."""
        if cls._key_name(key) in {"caps_lock", "capslock", "caps lock"}:
            return True
        # On macOS, pynput may expose this toggle as a raw virtual key code.
        return sys.platform == "darwin" and getattr(key, "vk", None) == 57

    @classmethod
    def parse_hotkey(cls, hotkey):
        parsed_keys = keyboard.HotKey.parse(hotkey)
        if not any(cls._key_name(key) not in cls.MODIFIER_NAMES for key in parsed_keys):
            raise ValueError("The hotkey must include a non-modifier key")
        if not any(cls._key_name(key) in cls.MODIFIER_NAMES for key in parsed_keys):
            raise ValueError("The hotkey must include at least one modifier")
        return parsed_keys

    def set_hotkey(self, hotkey):
        """Update the chord without stopping/restarting the OS keyboard listener."""
        parsed_keys = self.parse_hotkey(hotkey)
        trigger_keys = {
            self._key_name(key) for key in parsed_keys
            if self._key_name(key) not in self.MODIFIER_NAMES
        }
        required_modifiers = {
            self._normalized_modifier_name(key) for key in parsed_keys
            if self._key_name(key) in self.MODIFIER_NAMES
        }
        hotkey_state = keyboard.HotKey(parsed_keys, self._on_hotkey_activated)

        with self._state_lock:
            self.hotkey = hotkey
            self._parsed_keys = tuple(parsed_keys)
            self.hotkey_state = hotkey_state
            self.trigger_keys = trigger_keys
            self.required_modifiers = required_modifiers
            self._active_key = None
            self._active_darwin_keycode = None
            self._pending_darwin_keydowns.clear()
            self._suppressed_darwin_keycodes.clear()

    def on_press(self, key, injected=False):
        if injected or key is None:
            return

        try:
            if self._is_caps_lock(key):
                return
            listener = self.listener
            if listener is None:
                return
            canonical_key = listener.canonical(key)
            # pynput's canonical() drops the virtual key code for character keys,
            # so keep the native value from the original macOS event key.
            active_keycode = getattr(key, "vk", None)
            try:
                active_keycode = int(active_keycode) if active_keycode is not None else None
            except (TypeError, ValueError):
                active_keycode = None

            with self._state_lock:
                self._active_key = self._key_name(canonical_key)
                self._active_darwin_keycode = active_keycode
                try:
                    # HotKey waits for the complete chord; modifiers alone never
                    # activate Clippy. The main key must still be pressed last.
                    self.hotkey_state.press(canonical_key)
                finally:
                    self._active_key = None
                    self._active_darwin_keycode = None
        except Exception:
            # A platform-specific keyboard event must never take down the listener.
            LOGGER.exception("Ignoring unsupported keyboard press (%s)", type(key).__name__)

    def on_release(self, key, injected=False):
        if injected or key is None:
            return

        try:
            if self._is_caps_lock(key):
                return
            listener = self.listener
            if listener is None:
                return
            canonical_key = listener.canonical(key)
            with self._state_lock:
                self.hotkey_state.release(canonical_key)
        except Exception:
            LOGGER.exception("Ignoring unsupported keyboard release (%s)", type(key).__name__)

    def _on_hotkey_activated(self):
        # Ignore activation if the chord became complete by pressing a modifier
        # after the main key; require the configured non-modifier key last.
        # pynput invokes this while handling the key-down event, before its
        # Darwin intercept runs. Record that exact event for selective suppression.
        should_emit = False
        with self._state_lock:
            if self._active_key in self.trigger_keys:
                keycode = self._active_darwin_keycode
                if sys.platform == "darwin" and keycode is not None:
                    self._pending_darwin_keydowns.add(keycode)
                should_emit = True

        if should_emit:
            LOGGER.info("Configured global hotkey was activated.")
            self.signal.triggered.emit()

    def _intercept_darwin_event(self, event_type, event):
        """Consume only the trigger key that completed the configured chord."""
        quartz = self._quartz
        if quartz is None:
            return event

        if event_type not in (quartz.kCGEventKeyDown, quartz.kCGEventKeyUp):
            return event

        try:
            keycode = int(quartz.CGEventGetIntegerValueField(
                event, quartz.kCGKeyboardEventKeycode))
            with self._state_lock:
                if event_type == quartz.kCGEventKeyDown:
                    # Keep consuming key-repeat events until the physical key-up.
                    if keycode in self._suppressed_darwin_keycodes:
                        return None

                    # pynput dispatches on_press before invoking this intercept.
                    # That callback has already verified the full chord and
                    # queued this exact physical keycode; no second, potentially
                    # divergent key/flag interpretation is needed here.
                    if keycode not in self._pending_darwin_keydowns:
                        return event

                    self._pending_darwin_keydowns.discard(keycode)
                    self._suppressed_darwin_keycodes.add(keycode)
                    return None

                # Consume the matching key-up as well so the active app never
                # receives an incomplete key pair. Clear both sets defensively
                # if macOS delivered the release without a corresponding down.
                should_suppress = (
                    keycode in self._suppressed_darwin_keycodes
                    or keycode in self._pending_darwin_keydowns
                )
                self._suppressed_darwin_keycodes.discard(keycode)
                self._pending_darwin_keydowns.discard(keycode)
                return None if should_suppress else event
        except Exception:
            # Fail open: never swallow a user's keystroke if Quartz cannot inspect it.
            LOGGER.exception("Could not inspect macOS hotkey event")
            return event

    def _keyboard_listener_class(self):
        """Use a keyboard-only macOS event tap and recover if macOS disables it.

        Avoiding NSSystemDefined events also avoids AppKit conversion of media keys,
        which has caused native Caps Lock crashes on recent macOS releases.
        """
        if sys.platform != "darwin":
            return keyboard.Listener

        quartz = importlib.import_module("Quartz")
        self._quartz = quartz
        event_mask = (
            quartz.CGEventMaskBit(quartz.kCGEventKeyDown)
            | quartz.CGEventMaskBit(quartz.kCGEventKeyUp)
            | quartz.CGEventMaskBit(quartz.kCGEventFlagsChanged)
        )
        disabled_events = {
            quartz.kCGEventTapDisabledByTimeout,
            quartz.kCGEventTapDisabledByUserInput,
        }

        # pynput normally leaves its tap listen-only, which lets Cmd+Shift+V
        # reach the foreground app and can make macOS play its "unassigned key"
        # sound. A Darwin intercept lets us consume only Clippy's configured
        # trigger key, while leaving every other keystroke untouched.
        def create_event_tap(listener):
            listener._clippy_event_tap = keyboard.Listener._create_event_tap(listener)
            return listener._clippy_event_tap

        def recover_disabled_tap(listener, proxy, event_type, event, refcon):
            if event_type in disabled_events:
                LOGGER.warning(
                    "macOS disabled the keyboard event tap (event_type=%r); re-enabling",
                    event_type,
                )
                try:
                    event_tap = getattr(listener, "_clippy_event_tap", None)
                    if event_tap is not None:
                        quartz.CGEventTapEnable(event_tap, True)
                except Exception:
                    LOGGER.exception("Could not re-enable macOS keyboard event tap")
                return event
            return keyboard.Listener._handler(
                listener, proxy, event_type, event, refcon
            )

        return type(
            "ClippyKeyboardListener",
            (keyboard.Listener,),
            {
                "_EVENTS": event_mask,
                "_create_event_tap": create_event_tap,
                "_handler": recover_disabled_tap,
                # pynput uses the immediate subclass module to recognize
                # darwin_intercept; keep it under its Darwin backend namespace.
                "__module__": keyboard.Listener.__module__,
            },
        )

    def run(self):
        LOGGER.info(
            "Hotkey listener worker starting: platform=%s hotkey=%s",
            sys.platform, self.hotkey,
        )
        while not self._stop_requested.is_set():
            listener = None
            try:
                listener_class = self._keyboard_listener_class()
                LOGGER.info("Creating pynput listener: %s", listener_class.__name__)
                listener_options = {
                    "on_press": self.on_press,
                    "on_release": self.on_release,
                }
                if sys.platform == "darwin":
                    listener_options["darwin_intercept"] = self._intercept_darwin_event

                listener = listener_class(**listener_options)
                with self._state_lock:
                    self.listener = listener
                    self.hotkey_state = keyboard.HotKey(
                        self._parsed_keys, self._on_hotkey_activated
                    )
                    self._active_key = None
                    self._active_darwin_keycode = None
                    self._pending_darwin_keydowns.clear()
                    self._suppressed_darwin_keycodes.clear()
                    if not self._stop_requested.is_set():
                        listener.start()
                        LOGGER.info(
                            "pynput listener started: trusted=%r alive=%r",
                            getattr(listener, "IS_TRUSTED", None), listener.is_alive(),
                        )

                if self._stop_requested.is_set():
                    break
                listener.join()
                if self._stop_requested.is_set():
                    break

                is_trusted = getattr(listener, "IS_TRUSTED", None)
                listener_exception = getattr(listener, "exception", None)
                LOGGER.warning(
                    "pynput listener stopped: trusted=%r exception=%r",
                    is_trusted, listener_exception,
                )
                if is_trusted is False:
                    if not self._reported_untrusted:
                        LOGGER.error(
                            "macOS blocked Clippy's keyboard listener; "
                            "the event tap is not trusted."
                        )
                    self._reported_untrusted = True
                else:
                    self._reported_untrusted = False
                    LOGGER.warning("Keyboard listener stopped unexpectedly; restarting.")
            except Exception:
                if not self._stop_requested.is_set():
                    LOGGER.exception("pynput listener stopped unexpectedly")
            finally:
                with self._state_lock:
                    if self.listener is listener:
                        self.listener = None
                    self.hotkey_state = keyboard.HotKey(
                        self._parsed_keys, self._on_hotkey_activated
                    )
                    self._active_key = None
                    self._active_darwin_keycode = None
                    self._pending_darwin_keydowns.clear()
                    self._suppressed_darwin_keycodes.clear()

            if self._stop_requested.wait(self.LISTENER_RETRY_SECONDS):
                break

    def stop(self):
        self._stop_requested.set()
        with self._state_lock:
            listener = self.listener
        if listener is not None:
            listener.stop()
        if self.isRunning():
            self.wait()


class PinButton(QPushButton):
    """A small checkable button drawn as an outlined pin; fills white when pinned."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setFixedSize(22, 22)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")
        self.setToolTip("Pin")

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)

    @staticmethod
    def _pin_path(rect: QRectF) -> QPainterPath:
        """Builds a simple thumbtack-style pin silhouette inside `rect`."""
        w, h = rect.width(), rect.height()
        x, y = rect.left(), rect.top()

        head_d = w * 0.62
        head_rect = QRectF(x + (w - head_d) / 2, y, head_d, head_d)

        path = QPainterPath()
        path.addEllipse(head_rect)

        needle = QPainterPath()
        needle.moveTo(x + w * 0.38, y + head_d * 0.85)
        needle.lineTo(x + w * 0.62, y + head_d * 0.85)
        needle.lineTo(x + w * 0.5, y + h)
        needle.closeSubpath()

        path.addPath(needle)
        return path

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = QRectF(self.rect().adjusted(3, 2, -3, -2))
        path = self._pin_path(rect)

        if self.isChecked():
            painter.setBrush(QBrush(QColor("#ffffff")))
            painter.setPen(QPen(QColor("#ffffff"), 1))
        else:
            color = QColor("#ffffff") if self.underMouse() else QColor("#999999")
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(color, 1.4))

        painter.drawPath(path)


class DeleteButton(QPushButton):
    """Small 'x' button that removes a single history entry (pinned or not)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(20, 20)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")
        self.setToolTip("Remove")

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect().adjusted(6, 6, -6, -6)
        color = QColor("#ff5555") if self.underMouse() else QColor("#777777")
        pen = QPen(color, 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawLine(rect.topLeft(), rect.bottomRight())
        painter.drawLine(rect.topRight(), rect.bottomLeft())


class HistoryRowWidget(QWidget):
    """Row rendered inside the list: type-aware preview + pin/delete toggles.

    Clicking anywhere on the row except the two buttons copies the item to
    the system clipboard; it never pastes into another app.
    """

    MONOSPACE = "'SF Mono', Menlo, Consolas, monospace"
    ELIDE_WIDTH = 170

    activated = Signal()
    pin_toggled = Signal()
    delete_requested = Signal()

    def __init__(self, item, parent=None):
        super().__init__(parent)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(6)

        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(28, 28)
        # Each preview is sized once before display; avoid a second scaling pass.
        self.icon_label.setScaledContents(False)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.text_label = QLabel(self)
        self.text_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self._build_content(item)

        self.pin_btn = PinButton(self)
        self.pin_btn.setChecked(bool(item.get("pinned", False)))
        self.pin_btn.clicked.connect(self.pin_toggled.emit)

        self.delete_btn = DeleteButton(self)
        self.delete_btn.clicked.connect(self.delete_requested.emit)

        layout.addWidget(self.icon_label)
        layout.addWidget(self.text_label, 1)
        layout.addWidget(self.pin_btn)
        layout.addWidget(self.delete_btn)

    def _elide(self, text):
        fm = self.text_label.fontMetrics()
        return fm.elidedText(text, Qt.TextElideMode.ElideRight, self.ELIDE_WIDTH)

    def _build_content(self, item):
        """(Re)renders icon + text for the given item; safe to call again later
        once async data (e.g. a fetched favicon/title) becomes available."""
        if item["type"] == "image":
            image: QImage = item["data"]
            pixmap = item.get("_thumbnail")
            if pixmap is None:
                pixmap = QPixmap.fromImage(image).scaled(
                    28, 28,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                # Reuse the tiny preview when search/filter changes rebuild rows.
                item["_thumbnail"] = pixmap

            self.icon_label.show()
            self.icon_label.setText("")
            self.icon_label.setPixmap(pixmap)
            self.icon_label.setStyleSheet("background: transparent; border-radius: 4px;")
            self.text_label.setStyleSheet("color: #cccccc; font-size: 13px; background: transparent;")
            self.text_label.setText(self._elide(" [Image / Screenshot]"))
            return

        raw_text = " ".join(item["data"].split())
        kind = item.get("kind", "text")

        if kind == "color":
            color = QColor(raw_text.strip())
            if not color.isValid():
                color = QColor("#666666")
            self.icon_label.show()
            self.icon_label.setText("")
            self.icon_label.setPixmap(QPixmap())
            self.icon_label.setStyleSheet(
                f"background-color: {color.name()}; border-radius: 6px; border: 1px solid #444444;"
            )
            self.text_label.setStyleSheet(
                f"color: {color.name()}; font-size: 13px; font-family: {self.MONOSPACE}; background: transparent;"
            )
            self.text_label.setText(self._elide(raw_text))

        elif kind == "url":
            self.icon_label.show()
            favicon_b64 = item.get("link_favicon_b64")
            dpr = max(1.0, self.icon_label.devicePixelRatioF())
            pixmap = item.get("_favicon_pixmap")
            if favicon_b64 and (
                pixmap is None or item.get("_favicon_pixmap_dpr") != dpr
            ):
                image = item.get("_favicon_source_image")
                if image is None:
                    image = QImage()
                    image.loadFromData(base64.b64decode(favicon_b64))
                    if not image.isNull():
                        item["_favicon_source_image"] = image

                pixmap = None
                if not image.isNull():
                    # Render at device resolution for Retina screens. Use nearest-
                    # neighbor only when enlarging a low-resolution source, to
                    # keep edges crisp instead of introducing blur.
                    target_size = round(24 * dpr)
                    transform = (
                        Qt.TransformationMode.SmoothTransformation
                        if max(image.width(), image.height()) >= target_size
                        else Qt.TransformationMode.FastTransformation
                    )
                    pixmap = QPixmap.fromImage(image).scaled(
                        target_size,
                        target_size,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        transform,
                    )
                    pixmap.setDevicePixelRatio(dpr)
                    item["_favicon_pixmap"] = pixmap
                    item["_favicon_pixmap_dpr"] = dpr

            if pixmap is not None and not pixmap.isNull():
                self.icon_label.setText("")
                self.icon_label.setPixmap(pixmap)
                self.icon_label.setStyleSheet("background: transparent;")
            else:
                self.icon_label.setPixmap(QPixmap())
                self.icon_label.setText("\U0001F517")  # link emoji as a placeholder
                self.icon_label.setStyleSheet("background: transparent; font-size: 15px;")
            self.text_label.setStyleSheet("color: #6ab0f3; font-size: 13px; background: transparent;")
            self.text_label.setText(self._elide(item.get("link_title") or raw_text))

        elif kind == "code":
            self.icon_label.show()
            self.icon_label.setPixmap(QPixmap())
            self.icon_label.setText("</>")
            self.icon_label.setStyleSheet("background: transparent; color: #888888; font-size: 10px;")
            self.text_label.setStyleSheet(
                f"color: #cccccc; font-size: 12px; font-family: {self.MONOSPACE}; background: transparent;"
            )
            self.text_label.setText(self._elide(raw_text))

        else:
            self.icon_label.hide()
            self.text_label.setStyleSheet("color: #cccccc; font-size: 13px; background: transparent;")
            self.text_label.setText(self._elide(raw_text))

    def mousePressEvent(self, event):
        # Clicks that land on a button are consumed by the button itself and
        # never reach here, so any press we do see copies the row to clipboard.
        if event.button() == Qt.MouseButton.LeftButton:
            self.activated.emit()
        super().mousePressEvent(event)


class HotkeyCaptureField(QLineEdit):
    """Read-only field: click it, then press a modifier+key combo to record it.

    Supports letters/digits/symbols with at least one of Cmd/Ctrl/Alt/Shift
    held down. Function keys, arrows, etc. aren't mapped in this first pass.
    """

    def __init__(self, initial_hotkey, parent=None):
        super().__init__(parent)
        self.hotkey = initial_hotkey
        self.setReadOnly(True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setPlaceholderText("Click, then press a combo…")
        self.setText(self._display(initial_hotkey))

    @staticmethod
    def _display(hotkey):
        return hotkey.replace("<", "").replace(">", "").replace("+", " + ").title()

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt, Qt.Key.Key_Meta):
            return  # wait for the actual (non-modifier) key

        mods = event.modifiers()
        parts = []
        if mods & Qt.KeyboardModifier.MetaModifier:
            parts.append("<cmd>")
        if mods & Qt.KeyboardModifier.ControlModifier:
            parts.append("<ctrl>")
        if mods & Qt.KeyboardModifier.AltModifier:
            parts.append("<alt>")
        if mods & Qt.KeyboardModifier.ShiftModifier:
            parts.append("<shift>")

        text = event.text()
        if not parts or not text or not text.isprintable():
            return  # require at least one modifier plus a real character

        parts.append(text.lower())
        candidate = "+".join(parts)
        try:
            HotkeyListenerThread.parse_hotkey(candidate)
        except (KeyError, ValueError):
            return

        self.hotkey = candidate
        self.setText(self._display(self.hotkey))


class SettingsDialog(QDialog):
    """Settings panel for the hotkey, link previews, and screenshot capture."""

    def __init__(
        self,
        current_hotkey,
        fetch_previews,
        auto_import_screenshots=False,
        screenshot_folder=DEFAULT_SCREENSHOT_FOLDER,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Clippy Settings")
        self.setFixedWidth(340)
        self.screenshot_folder = os.path.abspath(os.path.expanduser(screenshot_folder))
        self.setStyleSheet("""
            QDialog { background-color: #1e1e1e; }
            QLabel { color: #cccccc; font-size: 12px; }
            QCheckBox { color: #cccccc; font-size: 12px; }
            QLineEdit {
                background-color: #2d2d2d; color: #ffffff; border: 1px solid #3c3c3c;
                border-radius: 6px; padding: 6px 10px; font-size: 13px;
            }
            QPushButton {
                background-color: #2d2d2d; color: #ffffff; border: 1px solid #3c3c3c;
                border-radius: 6px; padding: 6px 12px; font-size: 12px;
            }
            QPushButton:hover { background-color: #383838; }
        """)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self.hotkey_field = HotkeyCaptureField(current_hotkey, self)
        form.addRow("Global hotkey:", self.hotkey_field)

        self.hotkey_warning = QLabel(self)
        self.hotkey_warning.setWordWrap(True)
        form.addRow(self.hotkey_warning)
        self.hotkey_field.textChanged.connect(self._update_hotkey_warning)
        self._update_hotkey_warning()

        self.fetch_previews_checkbox = QCheckBox("Fetch link title && favicon (uses network)", self)
        self.fetch_previews_checkbox.setChecked(fetch_previews)
        form.addRow(self.fetch_previews_checkbox)

        self.screenshot_capture_checkbox = QCheckBox("Auto-add new images", self)
        self.screenshot_capture_checkbox.setChecked(auto_import_screenshots)
        form.addRow("Screenshots:", self.screenshot_capture_checkbox)

        folder_layout = QHBoxLayout()
        self.screenshot_folder_label = QLabel(self)
        self.screenshot_folder_label.setWordWrap(True)
        self.screenshot_folder_label.setToolTip(self.screenshot_folder)
        self._update_screenshot_folder_label()
        folder_layout.addWidget(self.screenshot_folder_label, 1)

        choose_folder_button = QPushButton("Choose…", self)
        choose_folder_button.setToolTip("Choose the folder where macOS saves screenshots")
        choose_folder_button.clicked.connect(self._choose_screenshot_folder)
        folder_layout.addWidget(choose_folder_button)
        form.addRow("Folder:", folder_layout)

        screenshot_hint = QLabel(
            "New image files saved here are added; existing files are ignored. "
            "macOS may ask for folder access.",
            self,
        )
        screenshot_hint.setWordWrap(True)
        screenshot_hint.setStyleSheet("color: #999999; font-size: 11px;")
        form.addRow(screenshot_hint)

        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if ok_button is not None:
            ok_button.setToolTip("Save")
        if cancel_button is not None:
            cancel_button.setToolTip("Cancel")
        layout.addWidget(buttons)

    def _choose_screenshot_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self,
            "Choose screenshot folder",
            self.screenshot_folder,
            QFileDialog.Option.ShowDirsOnly,
        )
        if folder:
            self.screenshot_folder = os.path.abspath(os.path.expanduser(folder))
            self._update_screenshot_folder_label()

    def _update_screenshot_folder_label(self):
        self.screenshot_folder_label.setText(self.screenshot_folder)
        self.screenshot_folder_label.setToolTip(self.screenshot_folder)

    def _update_hotkey_warning(self, _text=None):
        parsed_keys = HotkeyListenerThread.parse_hotkey(self.hotkey_field.hotkey)
        signature = frozenset(HotkeyListenerThread._key_name(key) for key in parsed_keys)
        warning = STANDARD_SHORTCUT_WARNINGS.get(signature)

        if warning:
            self.hotkey_warning.setStyleSheet("color: #ffb454; font-size: 11px;")
            self.hotkey_warning.setText(f"⚠ Not recommended: {warning}")
        else:
            self.hotkey_warning.setStyleSheet("color: #999999; font-size: 11px;")
            self.hotkey_warning.setText(
                "No known conflict in the built-in list; other apps may use this shortcut."
            )

    def result_values(self):
        return (
            self.hotkey_field.hotkey,
            self.fetch_previews_checkbox.isChecked(),
            self.screenshot_capture_checkbox.isChecked(),
            self.screenshot_folder,
        )


class ClipboardApp(QWidget):
    """Main application window for managing clipboard history."""

    MAX_HISTORY = 100

    def __init__(self):
        super().__init__()

        self.history = []
        self._content_index = {}   # dedup lookup: content-key -> item dict
        self._row_widgets = {}     # id(item) -> currently rendered row widget
        self.last_clip_text = ""
        self.last_image_key = None
        self.drag_position = QPoint()
        self.active_filter = "all"  # "all" | "text" | "image" | "link"

        self.hotkey = SETTINGS.value("hotkey", DEFAULT_HOTKEY, type=str)
        try:
            HotkeyListenerThread.parse_hotkey(self.hotkey)
        except (KeyError, ValueError) as error:
            LOGGER.warning(
                "Invalid saved hotkey %r; restoring the default: %s",
                self.hotkey, error,
            )
            self.hotkey = DEFAULT_HOTKEY
            SETTINGS.setValue("hotkey", self.hotkey)

        self.fetch_previews_enabled = SETTINGS.value("fetch_link_previews", False, type=bool)
        self.auto_import_screenshots = SETTINGS.value(
            "auto_import_screenshots", False, type=bool
        )
        saved_screenshot_folder = (
            SETTINGS.value("screenshot_folder", DEFAULT_SCREENSHOT_FOLDER, type=str)
            or DEFAULT_SCREENSHOT_FOLDER
        )
        self.screenshot_folder = os.path.abspath(os.path.expanduser(saved_screenshot_folder))
        self._screenshot_monitor_baselined = False
        self._screenshot_scan_warning_reported = False
        self._seen_screenshot_files = {}
        self._pending_screenshot_files = {}

        # UI widget declarations
        self.search_bar = None
        self.clear_btn = None
        self.settings_btn = None
        self.close_btn = None
        self.filter_all_btn = None
        self.filter_text_btn = None
        self.filter_image_btn = None
        self.filter_link_btn = None
        self.list_widget = None
        self.toast_label = None

        # Native Qt clipboard instance
        self.clipboard = QApplication.clipboard()
        self.network_manager = QNetworkAccessManager(self)

        # Restore items pinned in a previous session, before the window (and
        # its list) is built.
        self._load_pinned()

        self.init_ui()

        # React to clipboard changes via Qt's own signal instead of constant
        # polling - near-instant detection with virtually no idle CPU cost.
        self.clipboard.dataChanged.connect(self.check_clipboard)

        # Kept as a low-frequency safety net in case a particular source
        # doesn't reliably emit dataChanged.
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_clipboard)
        self.timer.start(3000)

        # Timer for hiding toast notifications
        self.toast_timer = QTimer(self)
        self.toast_timer.setSingleShot(True)
        self.toast_timer.timeout.connect(self.hide_toast)

        # Optional monitor for new image files in the macOS screenshot folder.
        self.screenshot_scan_timer = QTimer(self)
        self.screenshot_scan_timer.setInterval(1000)
        self.screenshot_scan_timer.timeout.connect(self._scan_screenshot_folder)
        self._configure_screenshot_monitor(
            self.auto_import_screenshots, self.screenshot_folder
        )

        # Global hotkey listener
        self.hotkey_signal = HotkeySignal()
        self.hotkey_signal.triggered.connect(self.toggle_window)
        self.listener_thread = HotkeyListenerThread(self.hotkey_signal, self.hotkey)
        LOGGER.info("Starting global hotkey listener for %s", self.hotkey)
        self.listener_thread.start()

    def init_ui(self):
        """Build and style the application interface."""
        self.setWindowTitle("Clippy")

        window_flags = (
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setWindowFlags(window_flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.resize(350, 520)

        # Dark theme styling matching dark grey popup UI
        self.setStyleSheet("""
            QWidget#MainFrame { 
                background-color: #1e1e1e; 
                border-radius: 12px; 
                border: 1px solid #333333; 
            }
            QLineEdit { 
                background-color: #2d2d2d; 
                color: #ffffff; 
                border: 1px solid #3c3c3c; 
                border-radius: 6px; 
                padding: 6px 10px; 
                font-size: 13px; 
            }
            QLineEdit:focus { border: 1px solid #007acc; }
            QPushButton { 
                background-color: #2d2d2d; 
                color: #aaaaaa; 
                border: 1px solid #3c3c3c; 
                border-radius: 6px; 
                padding: 6px 12px; 
                font-size: 12px; 
            }
            QPushButton:hover { background-color: #383838; color: #ffffff; }
            QPushButton:checked {
                background-color: #007acc;
                color: #ffffff;
                border: 1px solid #007acc;
            }
            QPushButton#IconBtn {
                background-color: transparent;
                color: #888888;
                border: none;
                font-size: 14px;
                padding: 2px 8px;
            }
            QPushButton#IconBtn:hover {
                color: #ffffff;
                background-color: #2d2d2d;
            }
            QPushButton#CloseBtn {
                background-color: transparent;
                color: #888888;
                border: none;
                font-size: 16px;
                font-weight: bold;
                padding: 2px 6px;
            }
            QPushButton#CloseBtn:hover {
                color: #ff5555;
                background-color: #2d2d2d;
            }
            QListWidget { 
                background-color: #252526; 
                color: #cccccc; 
                border: 1px solid #333333; 
                border-radius: 6px; 
                outline: none; 
            }
            QListWidget::item {
                padding: 0px;
                border-bottom: 1px solid #2d2d2d; 
                border-radius: 4px; 
            }
            QListWidget::item:hover { 
                background-color: #2a2d2e; 
            }
        """)

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)

        container = QWidget(self)
        container.setObjectName("MainFrame")
        container_layout = QVBoxLayout(container)
        container_layout.setContentsMargins(18, 18, 18, 18)

        # Top control bar
        top_layout = QHBoxLayout()
        self.search_bar = QLineEdit(self)
        self.search_bar.setPlaceholderText("Search text, links...")
        self.search_bar.setToolTip("Search title/domain")
        self.search_bar.textChanged.connect(lambda _text: self._render_list())
        top_layout.addWidget(self.search_bar)

        self.settings_btn = QPushButton("\u2699", self)  # gear
        self.settings_btn.setObjectName("IconBtn")
        self.settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_btn.setToolTip("Settings")
        self.settings_btn.clicked.connect(self.open_settings)
        top_layout.addWidget(self.settings_btn)

        self.clear_btn = QPushButton("Clear", self)
        self.clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_btn.setToolTip("Clear unpinned")
        self.clear_btn.clicked.connect(self.clear_history)
        top_layout.addWidget(self.clear_btn)

        # Close button to terminate the application
        self.close_btn = QPushButton("\u2715", self)
        self.close_btn.setObjectName("CloseBtn")
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("Quit")
        self.close_btn.clicked.connect(QApplication.quit)
        top_layout.addWidget(self.close_btn)

        container_layout.addLayout(top_layout)

        # Quick type filter row
        filter_layout = QHBoxLayout()
        self.filter_all_btn = QPushButton("All", self)
        self.filter_all_btn.setToolTip("All items")
        self.filter_text_btn = QPushButton("Text", self)
        self.filter_text_btn.setToolTip("Text items")
        self.filter_image_btn = QPushButton("Images", self)
        self.filter_image_btn.setToolTip("Images")
        self.filter_link_btn = QPushButton("Links", self)
        self.filter_link_btn.setToolTip("Links")

        self.filter_group = QButtonGroup(self)
        self.filter_group.setExclusive(True)
        for btn, kind in (
            (self.filter_all_btn, "all"),
            (self.filter_text_btn, "text"),
            (self.filter_image_btn, "image"),
            (self.filter_link_btn, "link"),
        ):
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked, k=kind: self.set_filter(k))
            self.filter_group.addButton(btn)
            filter_layout.addWidget(btn)
        self.filter_all_btn.setChecked(True)

        container_layout.addLayout(filter_layout)

        # History list widget
        self.list_widget = QListWidget(self)
        self.list_widget.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        self.list_widget.verticalScrollBar().setSingleStep(8)
        self.list_widget.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

        container_layout.addWidget(self.list_widget)
        main_layout.addWidget(container)
        self.setLayout(main_layout)

        # Small dark toast overlay next to cursor
        self.toast_label = QLabel("copied!", self)
        self.toast_label.setWindowFlags(
            Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
        )
        self.toast_label.setStyleSheet("""
            QLabel {
                background-color: #2d2d2d;
                color: #cccccc;
                border: 1px solid #3c3c3c;
                border-radius: 5px;
                padding: 4px 8px;
                font-size: 11px;
            }
        """)
        self.toast_label.hide()

        self._render_list()

    def show_toast(self, message="copied!"):
        """Show a small dark popup right next to the mouse cursor."""
        self.toast_label.setText(message)
        self.toast_label.adjustSize()

        cursor_pos = QCursor.pos()
        self.toast_label.move(cursor_pos.x() + 15, cursor_pos.y() + 15)
        self.toast_label.show()

        self.toast_timer.start(1000)

    def hide_toast(self):
        """Hide the mouse overlay popup."""
        self.toast_label.hide()

    def mousePressEvent(self, event):
        """Capture mouse position for window dragging."""
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_position = (
                    event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            )
            event.accept()

    def mouseMoveEvent(self, event):
        """Drag window framelessly across the screen."""
        if event.buttons() == Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self.drag_position)
            event.accept()

    # --- Settings / hotkey ------------------------------------------------

    def open_settings(self):
        dialog = SettingsDialog(
            self.hotkey,
            self.fetch_previews_enabled,
            self.auto_import_screenshots,
            self.screenshot_folder,
            self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            new_hotkey, fetch_previews, auto_import, screenshot_folder = dialog.result_values()
            if new_hotkey != self.hotkey:
                self.apply_hotkey(new_hotkey)
            self.fetch_previews_enabled = fetch_previews
            SETTINGS.setValue("fetch_link_previews", fetch_previews)
            self._configure_screenshot_monitor(auto_import, screenshot_folder)
            SETTINGS.setValue("auto_import_screenshots", auto_import)
            SETTINGS.setValue("screenshot_folder", self.screenshot_folder)

    def apply_hotkey(self, hotkey):
        """Update the live listener in place and persist the new combo."""
        self.listener_thread.set_hotkey(hotkey)
        self.hotkey = hotkey
        SETTINGS.setValue("hotkey", hotkey)

    def _configure_screenshot_monitor(self, enabled, folder):
        """Set up optional monitoring, ignoring images already in the folder."""
        if self.screenshot_scan_timer.isActive():
            self.screenshot_scan_timer.stop()

        self.auto_import_screenshots = bool(enabled)
        folder = folder or DEFAULT_SCREENSHOT_FOLDER
        self.screenshot_folder = os.path.abspath(os.path.expanduser(folder))
        self._screenshot_monitor_baselined = False
        self._screenshot_scan_warning_reported = False
        self._seen_screenshot_files.clear()
        self._pending_screenshot_files.clear()

        if not self.auto_import_screenshots:
            LOGGER.info("Automatic screenshot-folder import is disabled.")
            return

        # Establish the baseline immediately, so turning the option on never
        # floods history with images that were already in the chosen folder.
        self._scan_screenshot_folder()
        self.screenshot_scan_timer.start()
        LOGGER.info("Automatic screenshot-folder import enabled.")

    def _screenshot_folder_signatures(self):
        """Return file signatures for supported images directly in the folder."""
        signatures = {}
        with os.scandir(self.screenshot_folder) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(IMAGE_FILE_EXTENSIONS):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    # Files can disappear or still be moving while the folder is scanned.
                    continue

                path = os.path.abspath(entry.path)
                mtime_ns = getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))
                signatures[path] = (stat.st_size, mtime_ns, stat.st_ino)
        return signatures

    def _scan_screenshot_folder(self):
        """Import newly-created image files once their writes have settled."""
        if not self.auto_import_screenshots:
            return

        try:
            current_files = self._screenshot_folder_signatures()
        except OSError as error:
            if not self._screenshot_scan_warning_reported:
                LOGGER.warning(
                    "Cannot read the screenshot folder (%s): %s",
                    os.path.basename(self.screenshot_folder), error,
                )
                self._screenshot_scan_warning_reported = True
            return

        if self._screenshot_scan_warning_reported:
            LOGGER.info("Screenshot-folder access is available again.")
            self._screenshot_scan_warning_reported = False

        if not self._screenshot_monitor_baselined:
            self._seen_screenshot_files = current_files
            self._pending_screenshot_files.clear()
            self._screenshot_monitor_baselined = True
            LOGGER.info(
                "Screenshot-folder baseline initialized; ignoring %d existing images.",
                len(current_files),
            )
            return

        tracked_paths = set(self._seen_screenshot_files) | set(self._pending_screenshot_files)
        for path in tracked_paths - set(current_files):
            self._seen_screenshot_files.pop(path, None)
            self._pending_screenshot_files.pop(path, None)

        for path, signature in current_files.items():
            if self._seen_screenshot_files.get(path) == signature:
                self._pending_screenshot_files.pop(path, None)
                continue

            pending = self._pending_screenshot_files.get(path)
            if pending is None or pending["signature"] != signature:
                pending = {
                    "signature": signature,
                    "stable_scans": 0,
                    "read_failures": 0,
                }
            pending["stable_scans"] += 1
            self._pending_screenshot_files[path] = pending
            if pending["stable_scans"] < 2:
                continue

            image = QImage(path)
            if image.isNull():
                pending["read_failures"] += 1
                if pending["read_failures"] >= 8:
                    self._seen_screenshot_files[path] = signature
                    self._pending_screenshot_files.pop(path, None)
                    LOGGER.warning("Skipping an unreadable image in the screenshot folder.")
                continue

            if self._add_image_file_to_history(path, image):
                self._seen_screenshot_files[path] = signature
                self._pending_screenshot_files.pop(path, None)
                LOGGER.info("Automatically added a new image from the screenshot folder.")

    def _add_image_file_to_history(self, file_path, image=None):
        """Add or refresh a file-backed image item in clipboard history."""
        file_path = os.path.abspath(os.path.expanduser(file_path))
        image = image if image is not None else QImage(file_path)
        if image.isNull():
            return False

        key = ("image_path", file_path)
        existing = self._content_index.get(key)
        was_pinned = bool(existing and existing.get("pinned"))
        if existing is not None:
            self._remove_from_history(existing)

        item = {"type": "image", "data": image, "path": file_path, "pinned": was_pinned}
        self._add_to_history(item)
        self._enforce_history_limit()
        if was_pinned:
            self._save_pinned()
        self._render_list()
        return True

    # --- Persistence of pinned items ---------------------------------------

    @staticmethod
    def _make_image_key(image: QImage):
        """Fingerprint an image without copying its full pixel buffer."""
        image_size = image.sizeInBytes()
        sample_size = min(1000, image_size)
        sample = bytes(image.constBits()[:sample_size])
        return (image.width(), image.height(), image_size, hash(sample))

    @staticmethod
    def _content_key(item):
        """Stable key used for O(1) duplicate lookups."""
        if item["type"] == "text":
            return ("text", item["data"])
        if "path" in item:
            return ("image_path", item["path"])
        return ("image_key", item.get("key"))

    def _add_to_history(self, item, index=0):
        self.history.insert(index, item)
        self._content_index[self._content_key(item)] = item

    def _remove_from_history(self, item):
        """Remove one item from history + dedup index (list only, no widgets)."""
        try:
            self.history.remove(item)
        except ValueError:
            pass
        key = self._content_key(item)
        if self._content_index.get(key) is item:
            del self._content_index[key]

    @staticmethod
    def _serialize_item(item):
        """Turn a history entry into a JSON-safe dict for persisting pins."""
        if item["type"] == "text":
            payload = {"type": "text", "data": item["data"], "html": item.get("html", "")}
            if item.get("link_title"):
                payload["link_title"] = item["link_title"]
            if item.get("link_favicon_b64"):
                payload["link_favicon_b64"] = item["link_favicon_b64"]
            return payload

        image: QImage = item["data"]
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        image_b64 = base64.b64encode(bytes(buffer.data())).decode("ascii")
        buffer.close()
        return {"type": "image", "image_b64": image_b64, "path": item.get("path")}

    def _deserialize_item(self, raw):
        """Rebuild a history entry from a previously persisted dict, or None."""
        if raw.get("type") == "text":
            text = raw.get("data", "")
            item = {
                "type": "text",
                "data": text,
                "html": raw.get("html", ""),
                "pinned": True,
                "kind": classify_text(text),
            }
            if raw.get("link_title"):
                item["link_title"] = raw["link_title"]
                item["link_fetched"] = True
            if raw.get("link_favicon_b64"):
                item["link_favicon_b64"] = raw["link_favicon_b64"]
            return item

        if raw.get("type") == "image":
            try:
                png_bytes = base64.b64decode(raw.get("image_b64", ""))
            except (ValueError, TypeError):
                return None

            image = QImage()
            if not image.loadFromData(QByteArray(png_bytes), "PNG"):
                return None

            item = {"type": "image", "data": image, "pinned": True}
            saved_path = raw.get("path")
            if saved_path and os.path.isfile(saved_path):
                item["path"] = saved_path
            else:
                item["key"] = self._make_image_key(image)
            return item

        return None

    def _save_pinned(self):
        """Write every currently-pinned item to disk so a full quit doesn't lose them."""
        try:
            os.makedirs(APP_SUPPORT_DIR, exist_ok=True)
            payload = [self._serialize_item(it) for it in self.history if it.get("pinned")]
            tmp_path = PINNED_STORE_PATH + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp_path, PINNED_STORE_PATH)
        except OSError:
            LOGGER.exception("Failed to save pinned items")

    def _load_pinned(self):
        """Load items pinned in a previous session, most-recently-pinned first."""
        if not os.path.isfile(PINNED_STORE_PATH):
            return

        try:
            with open(PINNED_STORE_PATH, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, json.JSONDecodeError):
            LOGGER.exception("Failed to load pinned items")
            return

        restored = [item for item in (self._deserialize_item(raw) for raw in payload) if item]
        self.history = restored + self.history
        for item in restored:
            self._content_index[self._content_key(item)] = item

    def _enforce_history_limit(self):
        """Trim oldest UNPINNED entries once history exceeds MAX_HISTORY."""
        while len(self.history) > self.MAX_HISTORY:
            idx = next(
                (i for i in range(len(self.history) - 1, -1, -1) if not self.history[i].get("pinned")),
                None,
            )
            if idx is None:
                break  # everything left is pinned; stop trimming
            self._remove_from_history(self.history[idx])

    # --- Link preview fetching (opt-in, off by default) ---------------------

    def _maybe_fetch_link_preview(self, item):
        if not self.fetch_previews_enabled or item.get("link_fetched"):
            return
        item["link_fetched"] = True

        raw = item["data"].strip()
        url = QUrl(raw if "://" in raw else "http://" + raw)
        if not url.host():
            return

        self._start_preview_request(url, item, "page")

    @staticmethod
    def _favicon_url_from_page(page_url, page_data):
        parser = FaviconLinkParser()
        parser.feed(page_data.decode("utf-8", "ignore"))
        href = parser.best_href()
        icon_url = page_url.resolved(QUrl(href)) if href else page_url.resolved(QUrl("/favicon.ico"))
        if icon_url.scheme().lower() not in ("http", "https"):
            return None
        return icon_url

    def _request_google_favicon(self, item):
        """Use Google's favicon index only if the site's own icon cannot be read."""
        if item.get("_google_favicon_requested"):
            return

        raw = item["data"].strip()
        page_url = QUrl(raw if "://" in raw else "http://" + raw)
        if not page_url.host():
            return

        item["_google_favicon_requested"] = True
        favicon_url = QUrl(
            f"https://www.google.com/s2/favicons?sz=128&domain={page_url.host()}"
        )
        self._start_preview_request(favicon_url, item, "favicon_google")

    def _start_preview_request(self, url, item, kind):
        reply = self.network_manager.get(QNetworkRequest(url))
        reply.finished.connect(lambda: self._on_preview_reply(reply, item, kind))

    def _on_preview_reply(self, reply, item, kind):
        try:
            if reply.error() != reply.NetworkError.NoError:
                if kind == "favicon_direct":
                    self._request_google_favicon(item)
                elif kind == "page":
                    self._request_google_favicon(item)
                return

            data = bytes(reply.readAll())
            if kind in ("favicon_direct", "favicon_google"):
                image = QImage()
                if data and image.loadFromData(data):
                    item["link_favicon_b64"] = base64.b64encode(data).decode("ascii")
                    item.pop("_favicon_pixmap", None)
                    item.pop("_favicon_pixmap_dpr", None)
                    item.pop("_favicon_source_image", None)
                    if item.get("pinned"):
                        self._save_pinned()
                    self._refresh_row(item)
                elif kind == "favicon_direct":
                    self._request_google_favicon(item)
                return

            if kind == "page":
                match = TITLE_TAG_RE.search(data)
                if match:
                    title = re.sub(r"\s+", " ", match.group(1).decode("utf-8", "ignore")).strip()
                    if title:
                        item["link_title"] = html.unescape(title)[:200]

                favicon_url = self._favicon_url_from_page(reply.url(), data)
                if favicon_url is not None:
                    self._start_preview_request(favicon_url, item, "favicon_direct")
                else:
                    self._request_google_favicon(item)

                if item.get("pinned"):
                    self._save_pinned()
                # A newly fetched title can make a link match the active search.
                self._render_list()
        finally:
            reply.deleteLater()

    def _refresh_row(self, item):
        row = self._row_widgets.get(id(item))
        if row is not None:
            row._build_content(item)

    # --- Clipboard polling / recording --------------------------------------

    def check_clipboard(self):
        """Poll the clipboard to detect new text, rich text (HTML), or images."""
        mime_data = self.clipboard.mimeData()
        if mime_data is None:
            return

        # Respect apps (e.g. password managers) that mark a copy as private.
        if any(mime_data.hasFormat(t) for t in PRIVATE_MARKER_TYPES):
            return

        # 1. Handle copied image files from Desktop or Finder
        if mime_data.hasUrls():
            urls = mime_data.urls()
            if urls and urls[0].isLocalFile():
                file_path = urls[0].toLocalFile()
                if file_path.lower().endswith(IMAGE_FILE_EXTENSIONS):
                    if file_path != self.last_image_key:
                        if self._add_image_file_to_history(file_path):
                            self.last_image_key = os.path.abspath(file_path)
                            self.last_clip_text = ""
                    return

        # 2. Handle screenshots from memory
        if mime_data.hasImage():
            image: QImage = self.clipboard.image()
            if not image.isNull():
                img_key = self._make_image_key(image)

                if img_key != self.last_image_key:
                    self.last_image_key = img_key
                    self.last_clip_text = ""

                    key = ("image_key", img_key)
                    existing = self._content_index.get(key)
                    was_pinned = bool(existing and existing.get("pinned"))
                    if existing is not None:
                        self._remove_from_history(existing)

                    new_item = {"type": "image", "data": image, "key": img_key, "pinned": was_pinned}
                    self._add_to_history(new_item)
                    self._enforce_history_limit()
                    if was_pinned:
                        self._save_pinned()

                    self._render_list()

        # 3. Handle text with formatting (HTML + plain text fallback)
        elif mime_data.hasText():
            text = self.clipboard.text().strip()
            if not text:
                return

            html_text = mime_data.html() if mime_data.hasHtml() else ""

            if text != self.last_clip_text:
                self.last_clip_text = text
                self.last_image_key = None

                key = ("text", text)
                existing = self._content_index.get(key)
                was_pinned = bool(existing and existing.get("pinned"))
                if existing is not None:
                    self._remove_from_history(existing)

                kind = classify_text(text)
                new_item = {
                    "type": "text",
                    "data": text,
                    "html": html_text,
                    "pinned": was_pinned,
                    "kind": kind,
                }
                self._add_to_history(new_item)
                self._enforce_history_limit()
                if was_pinned:
                    self._save_pinned()
                if kind == "url":
                    self._maybe_fetch_link_preview(new_item)

                self._render_list()

    # --- List rendering ------------------------------------------------------

    def _sorted_history(self):
        """Pinned items first (in their existing relative order), then the rest."""
        return sorted(self.history, key=lambda it: 0 if it.get("pinned") else 1)

    def _add_item_to_widget(self, item):
        """Helper to create and insert a row (preview + pin/delete) into the list."""
        row = HistoryRowWidget(item)
        row.activated.connect(lambda it=item: self.copy_selected_to_clipboard(it))
        row.pin_toggled.connect(lambda it=item: self.toggle_pin(it))
        row.delete_requested.connect(lambda it=item: self.delete_item(it))

        list_item = QListWidgetItem()
        list_item.setSizeHint(row.sizeHint())
        self.list_widget.addItem(list_item)
        self.list_widget.setItemWidget(list_item, row)

        self._row_widgets[id(item)] = row

    @staticmethod
    def _searchable_text_for_item(item):
        """Combine clipboard text with searchable link title and domain metadata."""
        data = str(item.get("data", ""))
        searchable_parts = [data]

        if item.get("type") == "text" and item.get("kind") == "url":
            title = str(item.get("link_title", ""))
            raw_url = data.strip()
            try:
                parsed_url = urlsplit(
                    raw_url if "://" in raw_url else f"http://{raw_url}"
                )
                domain = (parsed_url.hostname or "").casefold()
            except ValueError:
                domain = ""

            searchable_parts.extend((title, domain))
            if domain.startswith("www."):
                searchable_parts.append(domain[4:])

        return " ".join(part for part in searchable_parts if part).casefold()

    def _render_list(self):
        """Rebuild the list with type filters and an all-words substring search."""
        query_words = self.search_bar.text().casefold().split() if self.search_bar else []

        self.list_widget.clear()
        self._row_widgets.clear()

        for item in self._sorted_history():
            is_link = item["type"] == "text" and item.get("kind") == "url"
            if self.active_filter == "text" and (
                item["type"] != "text" or is_link
            ):
                continue
            if self.active_filter == "image" and item["type"] != "image":
                continue
            if self.active_filter == "link" and not is_link:
                continue

            if query_words:
                if item["type"] != "text":
                    continue
                searchable_text = self._searchable_text_for_item(item)
                if not all(word in searchable_text for word in query_words):
                    continue

            self._add_item_to_widget(item)

    def set_filter(self, kind):
        self.active_filter = kind
        self._render_list()

    def toggle_pin(self, item):
        """Flip an entry's pinned state; pins are written to / removed from
        disk immediately, since only pinned items persist between launches."""
        item["pinned"] = not item.get("pinned", False)
        self._save_pinned()
        self._render_list()

    def delete_item(self, item):
        """Remove a single history entry (works for pinned entries too)."""
        was_pinned = item.get("pinned", False)
        self._remove_from_history(item)
        if was_pinned:
            self._save_pinned()
        self._render_list()

    def clear_history(self):
        """Wipe saved (unpinned) history and clear current clipboard.

        Pinned entries are intentionally kept - "Clear" is meant to sweep away
        clutter, not undo something the user deliberately pinned.
        """
        for item in [it for it in self.history if not it.get("pinned")]:
            self._remove_from_history(item)
        self.last_clip_text = ""
        self.last_image_key = None
        self.clipboard.clear()
        self._render_list()

    def copy_selected_to_clipboard(self, item):
        """Copy a history item back to the system clipboard without pasting it."""
        if not item:
            return

        if item["type"] == "text":
            text = item["data"]
            html_text = item.get("html", "")
            self.last_clip_text = text
            self.last_image_key = None

            mime = QMimeData()
            mime.setText(text)
            if html_text:
                mime.setHtml(html_text)
            self.clipboard.setMimeData(mime)

        elif item["type"] == "image":
            image: QImage = item["data"]
            if "path" in item:
                self.last_image_key = item["path"]
                new_mime = QMimeData()
                new_mime.setUrls([QUrl.fromLocalFile(item["path"])])
                new_mime.setImageData(image)
                self.clipboard.setMimeData(new_mime)
            else:
                self.last_image_key = item.get("key")
                self.clipboard.setImage(image)
            self.last_clip_text = ""

        self.show_toast()

    def _activate_native_application(self):
        """Bring the accessory app forward before focusing its window on macOS."""
        if sys.platform != "darwin":
            return
        try:
            appkit = importlib.import_module("AppKit")
            appkit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        except Exception:
            LOGGER.exception("Could not activate Clippy on macOS")

    def toggle_window(self):
        """Toggle window visibility strictly on shortcut call."""
        currently_visible = self.isVisible() and not self.isMinimized()
        LOGGER.info("Toggling clipboard window (currently_visible=%s)", currently_visible)
        if currently_visible:
            self.hide()
        else:
            self.search_bar.clear()
            self._render_list()
            self.showNormal()
            self.show()
            self.raise_()
            self._activate_native_application()
            self.activateWindow()
            self.search_bar.setFocus()

    def keyPressEvent(self, event):
        """Hide window on Escape key press."""
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(event)

    def shutdown(self):
        """Flush pinned items and stop background activity; safe to call twice."""
        self._save_pinned()
        if self.screenshot_scan_timer:
            self.screenshot_scan_timer.stop()
        if self.listener_thread:
            self.listener_thread.stop()

    def closeEvent(self, event):
        self.shutdown()
        event.accept()


if __name__ == "__main__":
    LOGGER.info("Entering Clippy application main")
    if sys.platform == "darwin":
        # Keep physical Command and Control keys distinct in Qt key events.
        mac_modifier_attr = getattr(
            Qt.ApplicationAttribute, "AA_MacDontSwapCtrlAndMeta", None
        )
        if mac_modifier_attr is not None:
            QApplication.setAttribute(mac_modifier_attr, True)

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet("""
        QToolTip {
            color: #cccccc;
            background-color: #2d2d2d;
            border: 1px solid #3c3c3c;
            border-radius: 5px;
            padding: 0px 2px;
            font-size: 11px;
        }
    """)

    window = ClipboardApp()
    app.aboutToQuit.connect(window.shutdown)
    LOGGER.info("Clippy initialized; entering Qt event loop")

    exit_code = app.exec()
    LOGGER.info("Qt event loop exited with code %s", exit_code)
    sys.exit(exit_code)
