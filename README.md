# S0's Audio Controls

S0AC is a tool to make a simple QOL change on your computer: mute your focused app or temporarily decrease its volume, creating an "ear plug effect". Version 1.4.3 adds Gaming mode so you can use a hotkey while holding movement keys.

## Updates (1.4.5)

Use **Check now** in Settings to check the latest stable GitHub release. **Auto-update from GitHub** is off by default. Enabling it checks immediately, at startup and every six hours. If a newer release is available, S0AC verifies the GitHub SHA-256 archive digest, ZIP contents and executable version, saves settings, then restarts automatically. Keep S0AC.exe in a writable folder with its original name. The previous executable is kept beside it as S0AC.previous.bak. Source runs only check versions. Uncheck the option to cancel an outstanding download before installation.

## Language and Themes

The app supports three languages: English, Russian and Ukrainian. There are 19 themes, including Classic Blue. Theme changes apply immediately while Settings stays open. Audio controls and hotkeys keep running. The theme list opens to the left of its button to prevent accidental selection on a repeated click.

## Desktop widget (1.4.1)

The borderless widget opens near the lower right of the current monitor's work area. It follows Windows scaling, and Settings expands upward. Enable **Always on top** in Settings to keep the visible widget above ordinary windows. This option is off by default and independent of Windows startup. Click the cross or press Esc outside hotkey capture to hide it in the tray. Open the window through its tray icon or menu; choose **Exit** to close the app completely. If the tray cannot be initialized, the window stays accessible and the cross exits S0AC. Starting S0AC again opens the existing window instead of running another copy.

## App usage

Download the Windows x64 ZIP from [Releases](https://github.com/MyersWannaCry/pyaudiocontrols/releases), unpack `S0AC.exe` to a permanent folder and run it. Python is not required for the EXE version.

Press a hotkey while your target app is focused:

- **F10** — decrease volume; press again to restore its original level.
- **F11** — toggle mute.
- **F12** — restart S0AC.

Use the slider to choose the reduction amount. With **Volume in percents** enabled, it removes a percentage of the current volume: 60 reduced by 20% becomes 48. With the switch off, it subtracts points from the volume scale: 60 minus 20 becomes 40. If you change the volume in another mixer after reducing it, S0AC preserves your manual change when you toggle restoration.

In Settings, choose **Default** to require only the assigned keys or **Gaming** to allow extra keys for all actions. For example, hold Shift + W and press F11 to toggle mute while moving. Press the trigger key last. The longest matching binding wins. Equally specific matches are skipped to avoid triggering the wrong action. Hover over **?** for help.

To change a hotkey, click its button and press the preferred key or combination. **Esc** cancels on release. Hold **Esc** for at least one second and release to remove any binding. Capture expires after 15 seconds. Invalid combinations or conflicts with another S0AC action keep the previous binding. Holding a hotkey does not repeat its action.

In Settings, assign **Raise volume** (initially unassigned). Each press adds 1 to 100 percentage points (default 10), capped at 100%, without toggling mute. This replaces temporary attenuation with the new level, even when starting at zero.

Open Settings and enable **Start with Windows** to launch S0AC in the tray after signing in. From version 1.4, run the new S0AC.exe manually from its permanent folder once. An existing S0AC.exe startup entry follows the new version or a moved copy of the same version. Disabled startup stays off. S0AC tracks the highest version in `%APPDATA%\S0AC\startup.json`. Older compatible releases cannot take over startup. Versions before 1.4 must be exited through the tray before upgrading. Later versions request a graceful exit from an older running copy. Duplicate launches show the running version. Independently created shortcuts and scheduled tasks are not changed. If Windows disabled it in Task Manager's Startup apps, enable it there too.

Settings and rotating logs are stored in `%APPDATA%\S0AC`. When updating from the original release, exit the old copy through the tray and keep its `config.txt` beside the new program for the first launch. Existing settings are imported when no `settings.json` is present.

S0AC controls matching executable-name audio sessions on the default playback device. Sessions with the same EXE name are controlled together; individual browser tabs are not selected separately. A normal exit attempts to restore temporary volume reductions for available, unchanged sessions. S0AC journals reductions in `recovery.json` before applying them. It attempts recovery at Windows shutdown and once at startup. For apps opened later, the first decrease press restores a matching pending level instead of reducing it again. Keep the same output device selected. If the journal cannot be written, a new reduction is skipped. Mute is not automatically cleared on exit.

## What's new in 1.4.0

- Restore temporary reductions after a reboot or a crash, even for apps opened later.
- Assign a volume-up hotkey and choose its step. Hold Esc for one second during capture to clear a binding.
- Switch themes without restarting and adapt window proportions to monitor size and Windows scaling.
- Transfer an existing startup registration to the new executable and hand off between compatible versions.

## What's new in 1.3

Compared with the original release:

- Updated to Python 3.14 x64 with pinned runtime dependencies.
- Added Windows startup in Settings and protection against duplicate launches.
- Fixed missed hotkeys, repeated actions while holding a key and blocking hotkey assignment.
- Fixed volume restoration after reaching zero, rounding drift and handling of multiple audio sessions. Mute now follows the actual Windows state.
- Moved audio commands to a dedicated worker, improved recovery after audio errors and fixed tray-related interface blocking.
- Added validated settings, atomic saving, old-config migration and rotating error logs.
- Moved the theme menu to the left of its button.
- Split the code into focused modules for audio, hotkeys, settings, startup and Windows instance handling.

## Run from source

Use Windows with standard Python 3.14 x64. Unpack the complete source archive and run these commands in the folder containing `main.py`:

```powershell
py -3.14 -m venv .venv314
.\.venv314\Scripts\python.exe -m pip install -r requirements.txt
.\.venv314\Scripts\python.exe main.py
```

On later launches, only the last command is needed. Keep the Python modules and resource folders together. Exit any previous S0AC copy before launching the updated source.

## Theme preview

![S0 Audio Controls GUI with themes](images/preview_gif.gif)
