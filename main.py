"""Tk stays on the main thread; all Core Audio COM objects stay on one worker."""
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import sys
import threading
from tkinter import messagebox

from settings import Settings, SettingsStore, data_directory

DATA_DIR = data_directory()
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else RESOURCE_DIR
log = logging.getLogger("S0AC")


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
    import win32gui
    import win32process
    from appearance import themes, translations, white_themes
    from audio import AudioEngine, AudioWorker
    from hotkeys import HotkeyManager
    from instance import SingleInstance
    from startup import StartupManager, launch_arguments, spawn_independent

    instance = SingleInstance(data_dir)
    if instance.already_running:
        if "--startup" not in sys.argv:
            instance.request_show()
        instance.close()
        return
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

    class LeftOpeningOptionMenu(ctk.CTkOptionMenu):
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
            self.startup = StartupManager(launch_arguments(startup=True))
            self.worker = AudioWorker(AudioEngine(AudioUtilities.GetAllSessions), comtypes.CoInitialize, comtypes.CoUninitialize)
            self.hotkeys = HotkeyManager(keyboard, {
                "keybind_mute": lambda: self.audio_action("mute"),
                "keybind_decrease": lambda: self.audio_action("decrease"),
                "keybind_restart": lambda: self.post(self.restart),
            })
            self.title("S0 Audio Controls")
            self.resizable(False, False)
            width, height = 340, 370
            x, y = max(0, self.winfo_screenwidth() - width - 20), max(0, self.winfo_screenheight() - height - 80)
            self.geometry(f"{width}x{height}+{x}+{y}")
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
            self.bind("<Unmap>", self.on_unmap)
            self.main_frame = ctk.CTkFrame(self, fg_color="transparent")
            self.settings_frame = ctk.CTkFrame(self, fg_color="transparent")
            self.build_main()
            self.build_settings()
            self.show_settings(False)
            self.update_language(preferences.language, persist=False)
            if enable_hotkeys:
                self.bind_initial_hotkeys()
            self.worker.start()
            self.after(50, self.poll)
            if self.create_tray():
                self.after(200, self.notify_hidden)
            else:
                self.show_window()

        def text(self, name):
            return translations[preferences.language][name]

        def image(self, light, dark):
            try:
                with Image.open(RESOURCE_DIR / "images" / light) as source:
                    light_image = source.copy()
                with Image.open(RESOURCE_DIR / "images" / dark) as source:
                    dark_image = source.copy()
                image = ctk.CTkImage(light_image=light_image, dark_image=dark_image, size=(45, 45))
                self.images.append(image)
                return image
            except (OSError, ValueError):
                log.warning("Optional image missing: %s", light)
                return None

        def build_main(self):
            frame = self.main_frame
            frame.grid_columnconfigure((0, 1), weight=1)
            ctk.CTkLabel(frame, text="S0 AudioControls", font=("Moderustic Bold", 18)).grid(row=0, column=0, columnspan=2, pady=12)
            ctk.CTkButton(frame, text="⚙", width=32, command=lambda: self.show_settings(True)).grid(row=0, column=1, sticky="e", padx=8)
            self.intensity = ctk.CTkLabel(frame, text="", font=("Moderustic Medium", 16))
            self.intensity.grid(row=1, column=0, columnspan=2, pady=4)
            self.slider = ctk.CTkSlider(frame, from_=1, to=100, number_of_steps=99, command=self.slider_event)
            self.slider.set(preferences.decrease_percentage)
            self.slider.grid(row=2, column=0, columnspan=2, padx=16, pady=8, sticky="ew")
            self.value_label = ctk.CTkLabel(frame, text="")
            self.value_label.grid(row=3, column=0, columnspan=2)
            self.relative = ctk.BooleanVar(value=preferences.checkbox_state)
            self.relative_switch = ctk.CTkSwitch(frame, text="", variable=self.relative, command=self.switch_event)
            self.relative_switch.grid(row=4, column=0, columnspan=2, pady=(4, 14))
            self.hotkey_buttons = {}
            for row, action, light, dark, fallback in (
                (5, "keybind_decrease", "volume-down.png", "volume-down-dark.png", "−"),
                (6, "keybind_mute", "volume-mute.png", "volume-mute-dark.png", "Mute"),
            ):
                image = self.image(light, dark)
                ctk.CTkLabel(frame, text="" if image else fallback, image=image).grid(row=row, column=0, padx=12, pady=5)
                button = ctk.CTkButton(frame, text="", height=45, width=170, command=lambda name=action: self.capture(name))
                button.grid(row=row, column=1, padx=(0, 16), pady=5)
                self.hotkey_buttons[action] = button

        def build_settings(self):
            frame = self.settings_frame
            frame.grid_columnconfigure(1, weight=1)
            self.settings_title = ctk.CTkLabel(frame, text="", font=("Moderustic Bold", 18))
            self.settings_title.grid(row=0, column=0, columnspan=2, pady=12)
            ctk.CTkButton(frame, text="←", width=32, command=lambda: self.show_settings(False)).grid(row=0, column=1, sticky="e", padx=8)
            self.theme_label = ctk.CTkLabel(frame, text="")
            self.theme_label.grid(row=1, column=0, padx=10, pady=12)
            self.theme_menu = LeftOpeningOptionMenu(frame, values=list(themes), command=self.set_theme)
            self.theme_menu.set(preferences.theme)
            self.theme_menu.grid(row=1, column=1, padx=10, pady=12)
            self.language_label = ctk.CTkLabel(frame, text="")
            self.language_label.grid(row=2, column=0, padx=10, pady=12)
            self.language_menu = ctk.CTkOptionMenu(frame, values=list(translations), command=self.update_language)
            self.language_menu.set(preferences.language)
            self.language_menu.grid(row=2, column=1, padx=10, pady=12)
            self.restart_label = ctk.CTkLabel(frame, text="")
            self.restart_label.grid(row=3, column=0, padx=10, pady=12)
            button = ctk.CTkButton(frame, text="", command=lambda: self.capture("keybind_restart"))
            button.grid(row=3, column=1, padx=10, pady=12)
            self.hotkey_buttons["keybind_restart"] = button
            self.startup_value = ctk.BooleanVar(value=False)
            self.startup_checkbox = ctk.CTkCheckBox(frame, text="", variable=self.startup_value, command=self.toggle_startup)
            self.startup_checkbox.grid(row=4, column=0, columnspan=2, padx=14, pady=20, sticky="w")
            try:
                self.startup_value.set(self.startup.is_enabled())
            except OSError:
                log.exception("Startup status unavailable")
                self.startup_checkbox.configure(state="disabled")

        def show_settings(self, show):
            self.cancel_capture()
            self.main_frame.pack_forget()
            self.settings_frame.pack_forget()
            (self.settings_frame if show else self.main_frame).pack(fill="both", expand=True)

        def update_language(self, choice, persist=True):
            preferences.language = choice
            for widget, name in ((self.intensity, "intensity"), (self.relative_switch, "percentage"),
                                 (self.settings_title, "settings"), (self.theme_label, "theme"),
                                 (self.language_label, "language"), (self.restart_label, "restart"),
                                 (self.startup_checkbox, "startup")):
                widget.configure(text=self.text(name))
            self.update_labels()
            if self.tray:
                self.tray.update_menu()
            if persist:
                self.schedule_save()

        def update_labels(self):
            value = preferences.decrease_percentage
            self.value_label.configure(text=f"{value}%" if preferences.checkbox_state else str(value))
            for action, button in self.hotkey_buttons.items():
                button.configure(text=getattr(preferences, action).upper())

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

        def set_theme(self, choice):
            previous = preferences.theme
            preferences.theme = choice
            if self.save_now():
                self.restart()
            else:
                preferences.theme = previous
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
                    setattr(preferences, action, "UNMAPPED")
            self.update_labels()

        def capture(self, action):
            self.cancel_capture()
            serial = self.capture_serial
            self.hotkey_buttons[action].configure(text=self.text("capture"))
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
            if key:
                try:
                    self.hotkeys.bind(action, key)
                    setattr(preferences, action, key)
                    self.schedule_save()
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
                self.worker.submit(action, name, preferences.decrease_percentage, preferences.checkbox_state)
            except (psutil.Error, OSError):
                log.warning("Focused process disappeared/inaccessible", exc_info=True)

        def post(self, callback):
            if not self.closing:
                self.events.put(callback)

        def poll(self):
            if self.closing:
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
                    pystray.MenuItem(lambda item: self.text("expand"), lambda icon, item: self.post(self.show_window), default=True),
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
            self.cancel_capture()
            if self.create_tray():
                self.withdraw()
                self.notify_hidden()
            else:
                self.show_window()

        def on_unmap(self, event):
            if event.widget is self and not self.closing and self.state() == "iconic":
                self.after_idle(self.hide_window)

        def show_window(self):
            self.deiconify()
            self.state("normal")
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

        def cleanup(self):
            self.closing = True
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
        run()
    except Exception as error:
        log.exception("S0AC could not start")
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, f"S0AC could not start:\n{error}\n\nLog: {DATA_DIR / 's0ac.log'}", "S0AC", 16)
        except Exception:
            pass
        sys.exit(1)
