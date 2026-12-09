# Changelog — branch `mtp-access`

This file records the changes of the `mtp-access` branch of this fork, on top
of FlyPath 6.0.1 (`c24dff5`, upstream `dronnix-io/FlyPath`). The official
FlyPath release history is kept in the `changelog` entry of `metadata.txt`,
which this branch leaves untouched.

The goal of the branch is direct MTP (USB) access to DJI controllers from
FlyPath on Linux and on Windows, through one shared code path, instead of the
Windows-only PowerShell scripts of the original plugin.

Status legend: **tested on RC** = checked by hand with a real controller;
**unit tested** = covered by `tests/` only.

## Unreleased

### Planned

- CI: keep `pyflakes` and `bandit` green with the code in `extra_packages/`.

### Changed — Windows uses WPD first, PowerShell as the fallback

- **Detect RC** on Windows scans the RC through WPD and names the waypoint
  folder `wpd:/<device>/<storage>/Android/.../waypoint`; when WPD is not
  available, sees no RC or no waypoint folder, the original PowerShell scan
  runs as before.
- **Send to DJI RC** on Windows writes the KMZ through WPD (safe replace) for
  a folder found by WPD; if that fails, the original PowerShell copy is tried
  with the same folder as a Windows Shell path (`DJI RC 2\...`), and both
  reasons are shown if it fails too. Folders picked with **Locate…** are
  Windows Shell paths and keep the PowerShell copy.
- **Send to DJI RC Plus (Pilot 2)** on Windows copies through WPD; when WPD
  finds no controller or no Download folder, the PowerShell copy runs.
- **Crash guard**: each WPD session writes a marker file in the temporary
  folder (`flypath-wpd-session`), removed when the session ends, also after a
  Python error. If QGIS crashes during a WPD call, the marker stays and
  FlyPath then uses PowerShell only. Environment variable `FLYPATH_MTP`
  (QGIS > Settings > Options > System > Environment): `powershell` never uses
  WPD; `wpd` always does, even after a crash. Deleting the marker file also
  turns WPD back on.
- MTP clients are now always closed after each operation (`_MtpSession`).
- `extra_packages/vendor/comtypes` removed: nothing uses it any more.
- Status: unit tested; to be tested on Windows with an RC.

### Added — Windows MTP library in pure ctypes, with writing

- `extra_packages/mtp_access_windows/mtp_access_windows.py` rewritten in pure
  `ctypes`: no `comtypes`, no code generated at run time, nothing written next
  to the module. Same public API as before (and as the Linux library), plus:
  - `stat()` (is folder, size, modification time);
  - `copy_to_device(local, device, path, overwrite)`: uploads a file
    (`CreateObjectWithPropertiesAndData`, stream `Write`, `Commit`). With
    `overwrite`, a **safe replace**: the new file is uploaded under a
    temporary name (`<name>.flypath-tmp`) first, then the old file is deleted
    and the new one renamed (`WPD_OBJECT_ORIGINAL_FILE_NAME`); if the device
    refuses the rename, the file is uploaded again under its final name and
    the temporary copy deleted. A failed upload leaves the old file untouched;
  - `delete(device, path)`;
  - `close()` releases every COM object; devices with the same name get
    " (2)", " (3)"... instead of hiding each other.
- Every COM call goes through one helper (`_ComPtr`), with each vtable slot
  and signature written once, next to its Windows SDK header declaration.
  Interface pointers are released exactly once; strings and PROPVARIANTs
  allocated by Windows are freed (CoTaskMemFree, PropVariantClear).
- `tests/test_windows_mtp.py`: runs the module on any OS against fake WPD COM
  objects (real vtables of ctypes callbacks, method order from the SDK
  headers), including leak checks: every COM object released, every
  allocation freed. These tests found a bug before any Windows run (a
  released pointer read after being cleared).
- `tools/check_mtp_windows.py`: standalone check against a real RC, outside
  QGIS (a crash then only stops the script, and its last line names the
  call). Read-only by default; `--write` adds two harmless writes: a test
  file in Download (upload, read back, delete) and one mission re-sent with
  the same bytes (safe replace).
- Status: unit tested (fake COM); to be tested on Windows with an RC.

### Changed — make the MTP layer OS-neutral and document it

- `controller_storage.py`: the Linux-only MTP functions (`_linux_*`) become
  OS-neutral (`_mtp_*`), ready for the Windows client: one code path finds the
  DJI Fly waypoint folder, lists missions, browses folders for Locate…,
  replaces a mission KMZ and copies to the Pilot 2 Download folder, whatever
  the MTP client. `copy_kmz_to_mtp_linux()` is renamed `copy_kmz_to_mtp()`.
  Locations are parsed through one table of URL schemes (`_LOCATION_SCHEMES`),
  so a Windows scheme can be added in one place.
- `flypath_dialog.py`: `_copy_kmz_to_mtp` also routes a waypoint folder given
  as an MTP URL to `controller_storage.copy_kmz_to_mtp` on Windows, so that
  wiring Windows in later needs no further change in the dialog. Windows
  Shell paths still use the original PowerShell copy.
- `extra_packages/mtp_access_kio_gvfs`: new public `MTPClient.stat()` (same as
  the private `_stat()`), used instead of reaching into `_stat()`.
- Detailed comments and docstrings on all the code of the branch: why MTP
  needs kioclient/gio for writing, what a "location" is, how each status of
  Detect RC is reached, the KDE 5/6 client choice.
- `CHANGELOG.md` (this file).
- No change in behaviour on Linux; Windows behaviour unchanged.

### Added — Send to DJI RC over MTP on Linux (`9bf5c44`)

- **Detect RC** on Linux finds the DJI Fly waypoint folder
  (`<storage>/Android/data/dji.go.v5/files/waypoint`) on any MTP device and
  lists its missions, with the same rules as on Windows: only the missions DJI
  Fly shows (`map_preview`), date and waypoints read from each KMZ, newest
  first. Works with:
  - KDE Plasma, through KIO (`kioclient`);
  - GNOME, XFCE and other gvfs desktops, through `gio` or the gvfs FUSE mount.
- **Locate…** on Linux lists the MTP devices as roots (for example
  "DJI RC 2 (USB)") and browses their folders.
- **Send to DJI RC** on Linux replaces the selected mission's KMZ, then checks
  its size on the RC. The KMZ is always written with
  `kioclient --noninteractive --overwrite copy` or `gio copy`, never through
  the gvfs FUSE mount, because MTP cannot rewrite a file in place.
- **Send to DJI RC Plus (Pilot 2)** on Linux copies the missions to the
  controller's Download folder, refusing names already there, as on Windows.
- `mission_export.replace_controller()`: new `use_mtp` argument to force the
  MTP copier for a folder inside a gvfs MTP mount.
- `extra_packages/mtp_access_kio_gvfs`: KDE Plasma 6 support (`kiod6` with
  `kioclient`, or `kioclient6`) besides Plasma 5 (`kiod5` with `kioclient5`);
  new `kio_client()` returns the client in use.
- `tests/test_linux_mtp.py`: unit tests with a fake MTP device.
- Status: unit tested; to be tested on RC.

### Added — MTP libraries (`f546e77`)

- `extra_packages/mtp_access_kio_gvfs/mtp_access_kio_gvfs.py`: MTP client for
  Linux (KIO and gvfs backends).
- `extra_packages/mtp_access_windows/mtp_access_windows.py`: MTP client for
  Windows (Windows Portable Devices API), read-only for now.
- `extra_packages/vendor/comtypes`: comtypes 1.5.0 (MIT), used by the Windows
  client, with `exec()` removed for plugins.qgis.org.
