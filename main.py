"""Tk stays on the main thread; all Core Audio COM objects stay on one worker."""
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import sys
import threading
from tkinter import TclError, messagebox

from settings import Settings, SettingsStore, data_directory

DATA_DIR = data_directory()
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else RESOURCE_DIR
log = logging.getLogger("S0AC")


WIDGET_WIDTH = 320
MAIN_HEIGHT = 208
SETTINGS_HEIGHT = 470
EDGE_GAP = 12


def layout_scale(width, height, dpi):
    """Keep the footprint stable in logical pixels, shrinking for small work areas."""
    return min(1.0, width / (WIDGET_WIDTH + 2 * EDGE_GAP) / dpi,
               height / (SETTINGS_HEIGHT + 2 * EDGE_GAP) / dpi)


def ensure_standard_streams():
    """pythonw/PyInstaller --windowed set streams to None; some libraries write to them."""
    opened = []
    for name in ('stdout', 'stderr'):
        if getattr(sys, name) is None:
            stream = open(os.devnull, 'w', encoding='utf-8')
            setattr(sys, name, stream)
            opened.append(stream)
    return opened


def configure_logging(directory=DATA_DIR):
    handlers = []
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(directory / "s0ac.log", maxBytes=1_000_000,
                                           backupCount=3, encoding="utf-8"))
    except OSError:
        if sys.stderr is not None:
            handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, handlers=handlers or [logging.NullHandler()])
    sys.excepthook = lambda kind, value, trace: log.error("Unhandled exception", exc_info=(kind, value, trace))
    threading.excepthook = lambda args: log.error("Worker exception", exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


def run(data_dir=DATA_DIR, on_ready=None, enable_hotkeys=True, restart_arguments=None):
    ensure_standard_streams()
    import updates
    import comtypes
    import customtkinter as ctk
    import keyboard
    from PIL import Image
    import psutil
    from pycaw.pycaw import AudioUtilities
    import pystray
    # Load the pywin32 support DLL before extensions that depend on it.
    # This also enables PyInstaller's pywintypes runtime hook in frozen builds.
    import pywintypes
    import win32con
    import win32api
    import win32gui
    import win32process
    from appearance import themes, translations, white_themes
    from audio import AudioEngine, AudioWorker
    from hotkeys import HotkeyManager
    from instance import SingleInstance, VERSION, VERSION_TEXT
    from startup import StartupManager, launch_arguments, spawn_independent

    automatic = "--startup" in sys.argv
    packaged = getattr(sys, "frozen", False)
    startup = StartupManager(launch_arguments(startup=True), history=data_dir / "startup.json")
    if automatic:
        try:
            if not startup.is_enabled() or startup.version < startup.latest()[0]:
                log.info("Ignoring superseded startup command")
                return
        except OSError:
            log.warning("Cannot verify startup registration", exc_info=True)
    instance = SingleInstance.acquire(data_dir)
    if instance.already_running:
        try:
            if not automatic:
                if packaged and instance.running_version < VERSION:
                    try:
                        startup.migrate()
                    except OSError:
                        log.warning("Startup migration deferred", exc_info=True)
                    instance.close()
                    language = "English"
                    try:
                        import json
                        saved = json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
                        if isinstance(saved, dict) and saved.get("language") in translations:
                            language = saved["language"]
                    except (OSError, ValueError, TypeError):
                        log.warning("Cannot read previous language", exc_info=True)
                    import ctypes
                    ctypes.windll.user32.MessageBoxW(None, translations[language]["exit_old"],
                                                     f"S0AC {VERSION_TEXT}", 64)
                else:
                    instance.request_show()
        finally:
            instance.close()
        return
    # A replacement binary must finish initialization before claiming startup.
    updating = packaged and "--updated" in sys.argv
    startup_editable = True
    try:
        if packaged and not updating and (not automatic or startup.is_enabled()):
            startup_editable = startup.migrate()
        else:
            startup_editable = startup.version >= startup.latest()[0]
    except OSError:
        startup_editable = False
        log.warning("Cannot verify startup ownership", exc_info=True)
    legacy_path = APP_DIR / "config.txt"
    if not legacy_path.exists():
        legacy_path = RESOURCE_DIR / "config.txt"
    store = SettingsStore(data_dir / "settings.json", legacy_path, translations, themes)
    try:
        preferences = store.load()
    except OSError:
        log.exception("Cannot read/migrate settings; using defaults")
        preferences = Settings()
    ctk.set_appearance_mode("light" if preferences.theme in white_themes else "dark")
    try:
        ctk.set_default_color_theme(str(RESOURCE_DIR / "themes" / themes[preferences.theme]))
    except Exception:
        log.exception("Custom theme unavailable; using built-in theme")
        ctk.set_default_color_theme("blue")

    class WidgetOptionMenu(ctk.CTkOptionMenu):
        def _update_dimensions_event(self, event):
            previous_height = self._current_height
            super()._update_dimensions_event(event)
            # CTk 6.0 redraws the square arrow after place() resizes the
            # control, but keeps the label padding from the original height.
            if self._current_height != previous_height and self._text_label.winfo_manager() == "grid":
                left = self._apply_widget_scaling(max(3, self._corner_radius))
                right = event.height + self._apply_widget_scaling(3)
                self._text_label.grid_configure(padx=(left, right))

    class LeftOpeningOptionMenu(WidgetOptionMenu):
        """Keep the native theme menu entirely left of its trigger button."""

        def _open_dropdown_menu(self):
            self.update_idletasks()
            menu = self._dropdown_menu
            # The menu's requested size is available before its native modal
            # loop starts. Both it and winfo_rootx use physical screen pixels.
            gap = max(1, round(self._apply_widget_scaling(8)))
            x = self.winfo_rootx() - menu.winfo_reqwidth() - gap
            menu.open(x, self.winfo_rooty())
            self._close_on_next_click = True

    class App(ctk.CTk):
        def __init__(self):
            super().__init__()
            self.withdraw()
            self.preferences = preferences
            self.events = queue.Queue()
            self.closing = self.restart_requested = self.notified = self.save_error_shown = False
            self.save_job = self.capture_job = self.tray = None
            self.capture_serial = 0
            self.images = []
            self.tray_failed = threading.Event()
            self.update_state = "unchecked"
            self.update_version = ""
            self.update_busy = False
            self.update_generation = 0
            self.startup = startup
            engine = AudioEngine(AudioUtilities.GetAllSessions, data_dir / "recovery.json",
                                 lambda: AudioUtilities.GetSpeakers().id)
            self.worker = AudioWorker(engine, comtypes.CoInitialize, comtypes.CoUninitialize)
            self.shutdown_window = None
            self.hotkeys = HotkeyManager(keyboard, {
                "keybind_increase": lambda: self.audio_action("increase"),
                "keybind_mute": lambda: self.audio_action("mute"),
                "keybind_decrease": lambda: self.audio_action("decrease"),
                "keybind_restart": lambda: self.post(self.restart),
            })
            self.hotkeys.set_game_mode(preferences.game_mode)
            self.title(f"S0 Audio Controls {VERSION_TEXT}")
            self.overrideredirect(True)
            self.layout_job = None
            self.widget_shape = None
            self.layout_scale = 1.0
            self.settings_visible = False
            self.bind("<Configure>", self.schedule_layout, add="+")
            try:
                self.iconbitmap(str(RESOURCE_DIR / "images" / "icon.ico"))
            except Exception:
                log.warning("Window icon unavailable", exc_info=True)
            for name in ("Moderustic-Bold.ttf", "Moderustic-Medium.ttf"):
                try:
                    ctk.FontManager.load_font(str(RESOURCE_DIR / "fonts" / name))
                except Exception:
                    log.warning("Custom font unavailable; using system fallback")
            self.protocol("WM_DELETE_WINDOW", self.hide_window)
            self.bind("<Escape>", self.escape_widget)
            self.main_frame = ctk.CTkFrame(self, fg_color="transparent")
            self.settings_frame = ctk.CTkFrame(self, fg_color="transparent")
            self.build_main()
            self.build_settings()
            self.show_settings(False)
            self.update_language(preferences.language, persist=False)
            self.apply_palette(ctk.ThemeManager.theme, ctk.get_appearance_mode())
            if enable_hotkeys:
                self.bind_initial_hotkeys()
            self.worker.start()
            try:
                # A hidden top-level window receives broadcasts even with Tk in the tray.
                wc = win32gui.WNDCLASS()
                wc.hInstance = win32api.GetModuleHandle(None)
                wc.lpszClassName = f"S0ACShutdown{id(self)}"
                wc.lpfnWndProc = {win32con.WM_QUERYENDSESSION: lambda *args: 1,
                                  win32con.WM_ENDSESSION: self.end_session,
                                  win32con.WM_DISPLAYCHANGE: self.display_changed,
                                  win32con.WM_SETTINGCHANGE: self.display_changed}
                atom = win32gui.RegisterClass(wc)
                self.shutdown_window = win32gui.CreateWindow(
                    atom, "", 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
            except Exception:
                log.exception("Shutdown notifications unavailable")
            self.after(50, self.poll)
            if packaged and len(sys.argv) == 3 and sys.argv[1] in ("--updated", "--update-failed"):
                self.update_state = "installed" if sys.argv[1] == "--updated" else "install_error"
                self.update_version = VERSION_TEXT
                self.refresh_updates()
                self.after(15000, updates.discard, APP_DIR / Path(sys.argv[2]).name)
                self.after(6 * 3600_000, self.periodic_check)
            else:
                self.after(3000, self.periodic_check)
            if self.create_tray():
                self.after(200, self.notify_hidden)
            else:
                self.show_window()

        def display_changed(self, *args):
            self.post(self.fit_monitor)
            return 0

        def schedule_layout(self, event):
            if event.widget is self and not self.closing and self.layout_job is None:
                self.layout_job = self.after(120, self.fit_monitor)

        def fit_monitor(self, opening=False):
            if self.layout_job is not None:
                self.after_cancel(self.layout_job)
                self.layout_job = None
            if self.closing:
                return
            try:
                monitor = (win32api.MonitorFromPoint(win32api.GetCursorPos()) if opening else
                           win32api.MonitorFromWindow(self.winfo_id(), win32con.MONITOR_DEFAULTTONEAREST))
                left, top, right, bottom = win32api.GetMonitorInfo(monitor)["Work"]
            except (OSError, pywintypes.error):
                left, top, right, bottom = 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()
            dpi = self._get_window_scaling() / self.layout_scale
            scale = layout_scale(right - left, bottom - top, dpi)
            if scale != self.layout_scale:
                self.layout_scale = scale
                ctk.set_window_scaling(scale)
                ctk.set_widget_scaling(scale)
            height = SETTINGS_HEIGHT if self.settings_visible else MAIN_HEIGHT
            pixels = dpi * scale
            margin = round(EDGE_GAP * pixels)
            width_px, height_px = round(WIDGET_WIDTH * pixels), round(height * pixels)
            x = max(left, right - width_px - margin)
            y = max(top, bottom - height_px - margin)
            # Tk accepts +-N for monitors to the left or above the primary screen.
            # CustomTkinter's geometry parser does not handle these coordinates.
            if (self.winfo_width(), self.winfo_height(), self.winfo_rootx(), self.winfo_rooty()) == (
                    width_px, height_px, x, y) and self.widget_shape == (width_px, height_px):
                return
            self.minsize(WIDGET_WIDTH, height)
            self.maxsize(WIDGET_WIDTH, height)
            self.tk.call("wm", "geometry", self._w, f"{width_px}x{height_px}+{x}+{y}")

            if self.widget_shape != (width_px, height_px):
                self.widget_shape = (width_px, height_px)
                self.after_idle(self.round_corners, width_px, height_px, round(24 * pixels))

        def round_corners(self, width, height, diameter):
            import ctypes
            from ctypes import wintypes
            try:
                hwnd = wintypes.HWND(win32gui.GetParent(self.winfo_id()))
                create = ctypes.windll.gdi32.CreateRoundRectRgn
                create.restype = wintypes.HANDLE
                region = create(0, 0, width + 1, height + 1, diameter, diameter)
                if region:
                    # Windows takes ownership only on success.
                    handle = wintypes.HANDLE(region)
                    if not ctypes.windll.user32.SetWindowRgn(hwnd, handle, True):
                        ctypes.windll.gdi32.DeleteObject(handle)
            except (OSError, pywintypes.error, AttributeError):
                log.warning("Rounded corners unavailable", exc_info=True)

        def text(self, name):
            return translations[preferences.language][name]

        def image(self, light, dark):
            try:
                with Image.open(RESOURCE_DIR / "images" / light) as source:
                    light_image = source.copy()
                with Image.open(RESOURCE_DIR / "images" / dark) as source:
                    dark_image = source.copy()
                image = ctk.CTkImage(light_image=light_image, dark_image=dark_image, size=(18, 18))
                self.images.append(image)
                return image
            except (OSError, ValueError):
                log.warning("Optional image missing: %s", light)
                return None

        def header(self, frame, settings=False):
            y = 24 / (SETTINGS_HEIGHT if settings else MAIN_HEIGHT)
            title = ctk.CTkLabel(frame, text="" if settings else "S0AC",
                                 font=("Moderustic Bold", 16), height=24)
            title.place(relx=.06, rely=y, anchor="w")
            if not settings:
                ctk.CTkLabel(frame, text=VERSION_TEXT, font=("Segoe UI", 11),
                             height=20).place(relx=.225, rely=y, anchor="w")
            for x, symbol, action in ((.80, "\u2190" if settings else "\u2699",
                                       lambda: self.show_settings(not settings)),
                                      (.91, "\u00d7", self.hide_window)):
                button = ctk.CTkButton(frame, text=symbol, width=28, height=26,
                                       font=("Segoe UI Symbol", 17), command=action)
                button.place(relx=x, rely=y, anchor="center")
                self.header_buttons.add(button)
            return title

        def build_main(self):
            frame = self.main_frame
            self.header_buttons = set()
            self.header(frame)
            self.intensity = ctk.CTkLabel(frame, text="", font=("Moderustic Medium", 14), height=22)
            self.intensity.place(relx=.06, rely=.30, anchor="w")
            self.value_label = ctk.CTkLabel(frame, text="", font=("Segoe UI", 14, "bold"), height=22)
            self.value_label.place(relx=.94, rely=.30, anchor="e")
            self.slider = ctk.CTkSlider(frame, from_=1, to=100, number_of_steps=99, command=self.slider_event)
            self.slider.set(preferences.decrease_percentage)
            self.slider.place(relx=.5, rely=.44, relwidth=.90, anchor="center")
            self.relative = ctk.BooleanVar(value=preferences.checkbox_state)
            self.relative_switch = ctk.CTkSwitch(frame, text="", variable=self.relative, command=self.switch_event)
            self.relative_switch.place(relx=.06, rely=.59, anchor="w")
            self.hotkey_buttons = {}
            self.button_images = {}
            for x, action, light, dark in (
                (.272, "keybind_decrease", "volume-down.png", "volume-down-dark.png"),
                (.728, "keybind_mute", "volume-mute.png", "volume-mute-dark.png"),
            ):
                self.button_images[action] = self.image(light, dark)
                button = ctk.CTkButton(frame, text="", image=self.button_images[action],
                                       font=("Segoe UI", 12), command=lambda name=action: self.capture(name))
                button.place(relx=x, rely=.815, relwidth=.424, relheight=.20, anchor="center")
                self.hotkey_buttons[action] = button

        def build_settings(self):
            frame = self.settings_frame
            self.settings_title = self.header(frame, settings=True)
            self.theme_label = ctk.CTkLabel(frame, text="")
            self.theme_menu = LeftOpeningOptionMenu(frame, values=list(themes), command=self.set_theme)
            self.theme_menu.set(preferences.theme)
            self.language_label = ctk.CTkLabel(frame, text="")
            self.language_menu = WidgetOptionMenu(frame, values=list(translations), command=self.update_language)
            self.language_menu.set(preferences.language)
            self.restart_label = ctk.CTkLabel(frame, text="")
            self.increase_label = ctk.CTkLabel(frame, text="")
            for action in ("keybind_restart", "keybind_increase"):
                self.hotkey_buttons[action] = ctk.CTkButton(
                    frame, text="", font=("Segoe UI", 12), command=lambda name=action: self.capture(name))
            self.increase_value = ctk.CTkLabel(frame, text="")
            self.increase_slider = ctk.CTkSlider(frame, from_=1, to=100, number_of_steps=99,
                                                command=self.increase_event)
            self.increase_slider.set(preferences.increase_percentage)
            for y, label, control in (
                (.235, self.theme_label, self.theme_menu),
                (.37, self.language_label, self.language_menu),
                (.505, self.restart_label, self.hotkey_buttons["keybind_restart"]),
                (.64, self.increase_label, self.hotkey_buttons["keybind_increase"]),
                (.765, self.increase_value, self.increase_slider),
            ):
                y *= 318 / SETTINGS_HEIGHT
                label.place(relx=.225, rely=y, anchor="center")
                height = .055 if control is self.increase_slider else .12
                control.place(relx=.685, rely=y, relwidth=.51, relheight=height * 318 / SETTINGS_HEIGHT, anchor="center")
            self.mode_buttons = []
            for gaming, x in ((False, .06), (True, .46)):
                button = ctk.CTkButton(frame, text="", height=32,
                                       command=lambda enabled=gaming: self.select_mode(enabled))
                button.place(relx=x, rely=286 / SETTINGS_HEIGHT, relwidth=.382, anchor="w")
                self.mode_buttons.append(button)
            self.mode_help = ctk.CTkButton(frame, text="?", width=26, height=26, corner_radius=13)
            self.mode_help.place(relx=.9, rely=286 / SETTINGS_HEIGHT, anchor="center")
            self.header_buttons.add(self.mode_help)
            self.mode_hint = ctk.CTkLabel(frame, text="", wraplength=254, justify="left",
                                          corner_radius=8, font=("Segoe UI", 13))
            self.mode_help.bind("<Enter>", self.show_mode_hint)
            self.mode_help.bind("<Leave>", self.hide_mode_hint)
            self.startup_value = ctk.BooleanVar(value=False)
            self.startup_checkbox = ctk.CTkCheckBox(frame, text="", variable=self.startup_value, command=self.toggle_startup)
            self.startup_checkbox.place(relx=.06, rely=326 / SETTINGS_HEIGHT, anchor="w")
            self.topmost_value = ctk.BooleanVar(value=preferences.always_on_top)
            self.topmost_checkbox = ctk.CTkCheckBox(frame, text="", variable=self.topmost_value,
                                                    command=self.toggle_topmost)
            self.topmost_checkbox.place(relx=.06, rely=362 / SETTINGS_HEIGHT, anchor="w")
            self.auto_value = ctk.BooleanVar(value=preferences.auto_update)
            self.auto_checkbox = ctk.CTkCheckBox(frame, text="", variable=self.auto_value,
                                                command=self.toggle_updates)
            self.auto_checkbox.place(relx=.06, rely=398 / SETTINGS_HEIGHT, anchor="w")
            self.update_status = ctk.CTkLabel(frame, text="", font=("Segoe UI", 12), justify="left",
                                              wraplength=169, anchor="w")
            self.update_status.place(relx=.06, rely=439 / SETTINGS_HEIGHT, relwidth=.54, anchor="w")
            self.check_button = ctk.CTkButton(frame, text="", width=105, command=self.check_updates)
            self.check_button.place(relx=.94, rely=439 / SETTINGS_HEIGHT, anchor="e")
            try:
                self.startup_value.set(self.startup.is_enabled())
                if not startup_editable:
                    self.startup_checkbox.configure(state="disabled")
            except OSError:
                log.exception("Startup status unavailable")
                self.startup_checkbox.configure(state="disabled")

        def show_mode_hint(self, event):
            self.mode_hint.place(relx=.5, rely=264 / SETTINGS_HEIGHT, relwidth=.90, relheight=.35, anchor="s")
            self.mode_hint.lift()

        def hide_mode_hint(self, event=None):
            self.mode_hint.place_forget()

        def select_mode(self, gaming):
            preferences.game_mode = gaming
            self.hotkeys.set_game_mode(gaming)
            self.style_modes(ctk.ThemeManager.theme)
            self.schedule_save()

        def style_modes(self, palette):
            for index, button in enumerate(self.mode_buttons):
                if index == preferences.game_mode:
                    button.configure(fg_color=palette["CTkButton"]["fg_color"],
                                     hover_color=palette["CTkButton"]["hover_color"],
                                     text_color=palette["CTkButton"]["text_color"])
                else:
                    button.configure(fg_color=palette["CTkFrame"]["fg_color"],
                                     hover_color=palette["CTkFrame"]["top_fg_color"],
                                     text_color=palette["CTkLabel"]["text_color"])
            self.mode_hint.configure(fg_color=palette["CTkFrame"]["fg_color"])

        def show_settings(self, show):
            self.hide_mode_hint()
            self.cancel_capture()
            self.settings_visible = show
            self.fit_monitor()
            self.main_frame.pack_forget()
            self.settings_frame.pack_forget()
            (self.settings_frame if show else self.main_frame).pack(fill="both", expand=True)

        def update_language(self, choice, persist=True):
            preferences.language = choice
            for widget, name in ((self.mode_buttons[0], "exact"), (self.mode_buttons[1], "gaming"),
                                 (self.mode_hint, "mode_hint"), (self.intensity, "intensity"), (self.relative_switch, "percentage"),
                                 (self.settings_title, "settings"), (self.theme_label, "theme"),
                                 (self.language_label, "language"), (self.restart_label, "restart"),
                                 (self.increase_label, "increase"), (self.startup_checkbox, "startup"),
                                 (self.topmost_checkbox, "always_on_top")):
                widget.configure(text=self.text(name))
            self.update_labels()
            self.refresh_updates()
            if self.tray:
                self.tray.update_menu()
            if persist:
                self.schedule_save()

        def update_labels(self):
            value = preferences.decrease_percentage
            self.value_label.configure(text=f"{value}%" if preferences.checkbox_state else str(value))
            self.increase_value.configure(text=f"+{preferences.increase_percentage}%")
            for action, button in self.hotkey_buttons.items():
                caption = getattr(preferences, action).upper() or self.text("unbound")
                button.configure(text=caption, image=self.button_images.get(action) if len(caption) <= 14 else None)

        def increase_event(self, value):
            preferences.increase_percentage = round(value)
            self.increase_value.configure(text=f"+{preferences.increase_percentage}%")
            self.schedule_save()

        def slider_event(self, value):
            preferences.decrease_percentage = round(value)
            self.update_labels()
            self.schedule_save()

        def switch_event(self):
            preferences.checkbox_state = bool(self.relative.get())
            self.update_labels()
            self.schedule_save()

        def schedule_save(self):
            if self.save_job is not None:
                self.after_cancel(self.save_job)
            self.save_job = self.after(350, self.save_now)

        def save_now(self):
            if self.save_job is not None:
                self.after_cancel(self.save_job)
                self.save_job = None
            try:
                store.save(preferences)
                self.save_error_shown = False
                return True
            except OSError:
                log.exception("Settings could not be saved")
                if not self.save_error_shown:
                    self.save_error_shown = True
                    self.error(self.text("save_error"))
                return False

        def refresh_updates(self):
            self.auto_checkbox.configure(text=self.text("auto_update"))
            self.check_button.configure(text=self.text("check_updates"),
                                        state="disabled" if self.update_busy else "normal")
            self.update_status.configure(text=self.text(self.update_state).format(self.update_version))

        def toggle_updates(self):
            previous = preferences.auto_update
            preferences.auto_update = bool(self.auto_value.get())
            if not self.save_now():
                preferences.auto_update = previous
                self.auto_value.set(previous)
                return
            self.update_generation += 1
            self.update_busy = False
            self.update_state = "unchecked"
            self.refresh_updates()
            if preferences.auto_update:
                self.check_updates()

        def periodic_check(self):
            if not self.closing:
                if preferences.auto_update:
                    self.check_updates()
                self.after(6 * 3600_000, self.periodic_check)

        def check_updates(self):
            if self.closing or self.update_busy:
                return
            self.update_busy = True
            self.update_state = "checking"
            self.refresh_updates()
            token = self.update_generation

            def check():
                try:
                    release = updates.latest_release()
                except Exception:
                    log.exception("Release check failed")
                    self.post(lambda: self.finish_check(token, "check_error"))
                    return
                self.post(lambda: self.release_found(token, release))

            threading.Thread(target=check, name="S0AC-check", daemon=True).start()

        def finish_check(self, token, state):
            if token == self.update_generation:
                self.update_busy = False
                self.update_state = state
                self.refresh_updates()

        def release_found(self, token, release):
            if token != self.update_generation:
                return
            self.update_version = release.text
            if release.version <= VERSION:
                self.finish_check(token, "up_to_date" if release.version == VERSION else "ahead")
                return
            if not packaged or not preferences.auto_update:
                self.finish_check(token, "available")
                return
            self.update_state = "downloading"
            self.refresh_updates()

            def prepare():
                try:
                    stage, checksum = updates.download(release, Path(sys.executable))
                except Exception:
                    log.exception("Cannot prepare update")
                    self.post(lambda: self.finish_check(token, "download_error"))
                    return
                if self.closing or token != self.update_generation:
                    updates.discard(stage)
                else:
                    self.post(lambda: self.apply_update(token, stage, checksum))

            threading.Thread(target=prepare, name="S0AC-download", daemon=True).start()

        def apply_update(self, token, stage, checksum):
            if token != self.update_generation or not preferences.auto_update:
                updates.discard(stage)
                return
            try:
                if not self.save_now():
                    raise OSError("Settings could not be saved before updating")
                spawn_independent([str(stage / "installer.exe"), "--apply-update",
                                   checksum, str(os.getpid())], cwd=stage)
            except OSError:
                log.exception("Cannot start updater")
                updates.discard(stage)
                self.finish_check(token, "install_error")
                return
            self.shutdown()

        def toggle_topmost(self):
            enabled = bool(self.topmost_value.get())
            try:
                self.attributes("-topmost", enabled)
            except TclError:
                self.topmost_value.set(preferences.always_on_top)
                raise
            preferences.always_on_top = enabled
            self.save_now()

        def toggle_startup(self):
            try:
                self.startup.set_enabled(bool(self.startup_value.get()))
                if self.startup_value.get() and self.startup.disabled_by_windows():
                    messagebox.showinfo("S0AC", self.text("startup_blocked"), parent=self)
            except OSError as error:
                log.exception("Startup change failed")
                self.error(str(error))
            finally:
                try:
                    self.startup_value.set(self.startup.is_enabled())
                except OSError:
                    self.startup_value.set(False)
                    self.startup_checkbox.configure(state="disabled")

        def _windows_set_titlebar_color(self, color_mode):
            # A borderless widget has no native title bar to repaint.
            pass

        def apply_palette(self, palette, mode):
            # ThemeManager only supplies defaults to newly constructed widgets.
            background = palette["CTk"]["fg_color"]
            self.configure(fg_color=background)
            for frame in (self.main_frame, self.settings_frame):
                frame.configure(fg_color=background)
                for widget in frame.winfo_children():
                    menu = isinstance(widget, ctk.CTkOptionMenu)
                    section = "CTkOptionMenu" if menu else type(widget).__name__
                    colors = {key: value for key, value in palette[section].items() if "color" in key}
                    if menu:
                        colors.update({"dropdown_" + key: value for key, value in
                                       palette["DropdownMenu"].items() if "color" in key})
                    if widget in self.header_buttons or widget in self.hotkey_buttons.values():
                        colors.update(fg_color=palette["CTkFrame"]["fg_color"],
                                      hover_color=palette["CTkFrame"]["top_fg_color"],
                                      text_color=palette["CTkLabel"]["text_color"])
                    widget.configure(**colors)
            self.style_modes(palette)
            ctk.set_appearance_mode(mode)

        def set_theme(self, choice):
            previous = preferences.theme
            if choice == previous:
                return
            old_palette = ctk.ThemeManager.theme
            old_mode = ctk.get_appearance_mode()
            try:
                ctk.set_default_color_theme(str(RESOURCE_DIR / "themes" / themes[choice]))
                self.apply_palette(ctk.ThemeManager.theme, "light" if choice in white_themes else "dark")
                preferences.theme = choice
                if self.save_now():
                    return
            except Exception:
                log.exception("Cannot apply theme %s", choice)
                self.error(self.text("theme_error"))
            preferences.theme = previous
            ctk.ThemeManager.theme = old_palette
            self.apply_palette(old_palette, old_mode)
            self.theme_menu.set(previous)

        def bind_initial_hotkeys(self):
            failures = []
            for action in self.hotkeys.callbacks:
                try:
                    self.hotkeys.bind(action, getattr(preferences, action))
                except Exception:
                    log.warning("Invalid/conflicting hotkey: %s", action, exc_info=True)
                    failures.append(action)
            for action in failures:
                try:
                    fallback = getattr(Settings(), action)
                    self.hotkeys.bind(action, fallback)
                    setattr(preferences, action, fallback)
                except Exception:
                    setattr(preferences, action, "")
            self.update_labels()

        def capture(self, action):
            self.cancel_capture()
            serial = self.capture_serial
            self.hotkey_buttons[action].configure(text=self.text("capture"), image=None)
            try:
                self.hotkeys.capture(lambda key: self.post(lambda: self.finish_capture(action, key, serial)))
                self.capture_job = self.after(15000, self.cancel_capture)
            except Exception as error:
                log.exception("Hotkey capture failed")
                self.update_labels()
                self.error(str(error))

        def finish_capture(self, action, key, serial):
            if serial != self.capture_serial:
                return
            self.cancel_capture()
            if key is not None:
                try:
                    self.hotkeys.bind(action, key)
                    setattr(preferences, action, key)
                    self.save_now()
                except Exception:
                    log.exception("Hotkey edit rejected")
                    self.error(self.text("hotkey_error"))
            self.update_labels()

        def cancel_capture(self):
            self.capture_serial += 1
            if self.capture_job is not None:
                self.after_cancel(self.capture_job)
                self.capture_job = None
            self.hotkeys.cancel_capture()
            if hasattr(self, "hotkey_buttons"):
                self.update_labels()

        def audio_action(self, action):
            try:
                window = win32gui.GetForegroundWindow()
                if not window:
                    return
                _, pid = win32process.GetWindowThreadProcessId(window)
                name = psutil.Process(pid).name()
                log.info("Audio request: action=%s pid=%s process=%s", action, pid, name)
                if action == "increase":
                    self.worker.submit(action, name, preferences.increase_percentage)
                else:
                    self.worker.submit(action, name, preferences.decrease_percentage, preferences.checkbox_state)
            except (psutil.Error, OSError, pywintypes.error):
                log.warning("Focused process disappeared/inaccessible", exc_info=True)

        def post(self, callback):
            if not self.closing:
                self.events.put(callback)

        def poll(self):
            if self.closing:
                return
            if instance.upgrade_requested():
                self.shutdown()
                return
            if instance.show_requested():
                self.show_window()
            for _ in range(32):
                try:
                    callback = self.events.get_nowait()
                except queue.Empty:
                    break
                try:
                    callback()
                except Exception:
                    log.exception("UI callback failed")
                if self.closing:
                    return
            self.after(50, self.poll)

        def open_from_tray(self, icon, item):
            # pystray activates its native window for context menus only.
            # Do the same on left click while Windows still associates the
            # user gesture with the notification callback, before Tk polls.
            try:
                handle = getattr(icon, "_hwnd", None)
                if handle:
                    win32gui.SetForegroundWindow(handle)
            except (OSError, pywintypes.error):
                log.debug("Tray activation refused", exc_info=True)
            # Tk marshals after() to the UI thread. Keep the native tray callback
            # free to process messages while Tk handles the focus change.
            if not self.closing:
                threading.Thread(target=self.schedule_tray_open, name="S0AC-open", daemon=True).start()

        def schedule_tray_open(self):
            if self.closing:
                return
            try:
                self.after(0, self.show_from_tray)
            except (RuntimeError, TclError):
                self.post(self.show_from_tray)

        def show_from_tray(self):
            if self.closing:
                return
            self.show_window()
            self.update_idletasks()
            try:
                # Tk's inner HWND is a child of the actual top-level window.
                hwnd = win32gui.GetParent(self.winfo_id()) or self.winfo_id()
                if win32gui.GetForegroundWindow() != hwnd:
                    win32gui.SetForegroundWindow(hwnd)
            except (OSError, pywintypes.error):
                log.debug("Widget activation refused", exc_info=True)

        def create_tray(self):
            if self.tray_failed.is_set():
                return False
            if self.tray:
                return True
            try:
                try:
                    with Image.open(RESOURCE_DIR / "images" / "icon.ico") as source:
                        image = source.copy()
                except OSError:
                    image = Image.new("RGBA", (32, 32), "#5a5ad2")
                self.tray = pystray.Icon("S0AC", image, "S0 Audio Controls", pystray.Menu(
                    pystray.MenuItem(lambda item: self.text("expand"), self.open_from_tray, default=True),
                    pystray.MenuItem(lambda item: self.text("exit"), lambda icon, item: self.post(self.shutdown)),
                ))
                icon = self.tray

                def tray_loop():
                    try:
                        # Windows supports Icon.run on a worker. Its setup thread
                        # inherits daemon=True, so failed native initialization
                        # cannot leave a non-daemon thread blocking process exit.
                        icon.run()
                    except Exception:
                        log.exception("Native tray loop failed")
                        self.tray_failed.set()
                        self.post(self.show_window)

                threading.Thread(target=tray_loop, name="S0AC-tray", daemon=True).start()
                self.after(1000, self.verify_tray)
                return True
            except Exception:
                log.exception("Tray unavailable; keeping window accessible")
                if self.tray:
                    self.tray.stop()
                self.tray = None
                return False

        def verify_tray(self):
            # Native tray initialization is asynchronous; its failure must not hide the UI.
            if not self.closing and (self.tray is None or not self.tray.visible):
                self.tray_failed.set()
                log.warning("Tray did not become visible; showing window")
                self.show_window()

        def notify_hidden(self):
            if self.notified or not self.tray:
                return
            self.notified = True
            try:
                self.tray.notify(self.text("notification"), "S0 AudioControls")
            except Exception:
                log.info("Tray notifications unavailable", exc_info=True)

        def hide_window(self):
            self.hide_mode_hint()
            self.cancel_capture()
            if self.create_tray():
                self.withdraw()
            else:
                self.shutdown()

        def escape_widget(self, event):
            if self.capture_job is None and not self.tray_failed.is_set():
                self.hide_window()

        def show_window(self):
            self.fit_monitor(opening=True)
            self.attributes("-topmost", preferences.always_on_top)
            self.deiconify()
            self.lift()
            self.focus_force()

        def error(self, message):
            self.show_window()
            messagebox.showerror("S0AC — " + self.text("error"), message, parent=self)

        def report_callback_exception(self, kind, value, trace):
            log.error("Tk callback failed", exc_info=(kind, value, trace))
            self.error(str(value))

        def restart(self):
            if not self.closing:
                self.restart_requested = True
                self.shutdown()

        def shutdown(self):
            if self.closing:
                return
            self.closing = True
            self.cancel_capture()
            self.save_now()
            self.quit()

        def end_session(self, hwnd, message, ending, flags):
            if ending:
                self.worker.close()
            return 0

        def cleanup(self):
            self.closing = True
            if self.shutdown_window:
                try:
                    win32gui.DestroyWindow(self.shutdown_window)
                except Exception:
                    log.warning("Could not destroy shutdown window", exc_info=True)
            for operation in (self.hotkeys.close, self.worker.close,
                              self.tray.stop if self.tray else lambda: None, self.destroy):
                try:
                    operation()
                except Exception:
                    log.exception("Cleanup operation failed")
            self.tray = None

    app = None
    restart_requested = False
    try:
        app = App()
        if updating:
            try:
                startup.migrate()
            except OSError:
                log.warning("Startup verification deferred after update", exc_info=True)
        if on_ready is not None:
            app.after(1200, lambda: on_ready(app))
        app.mainloop()
        restart_requested = app.restart_requested
    finally:
        try:
            if app is not None:
                app.cleanup()
        finally:
            instance.close()
    if restart_requested:
        spawn_independent(arguments=restart_arguments, cwd=APP_DIR)
    return restart_requested


if __name__ == "__main__":
    ensure_standard_streams()
    try:
        configure_logging()
        if (getattr(sys, "frozen", False) and Path(sys.executable).name == "installer.exe"
                and len(sys.argv) == 4 and sys.argv[1] == "--apply-update"):
            from updates import install
            install(APP_DIR, sys.argv[2], int(sys.argv[3]))
        else:
            run()
    except Exception as error:
        log.exception("S0AC could not start")
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, f"S0AC could not start:\n{error}\n\nLog: {DATA_DIR / 's0ac.log'}", "S0AC", 16)
        except Exception:
            pass
        sys.exit(1)
