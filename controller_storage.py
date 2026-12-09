"""Discover and read DJI Fly waypoint missions on drives and MTP controllers."""

import datetime
import os
import re
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import zipfile


_RC_EXIT_FOUND = 0
_RC_EXIT_NONE = 10
_RC_EXIT_DEVICE_NO_WP = 11
_RC_REL_PARTS = ['Android', 'data', 'dji.go.v5', 'files', 'waypoint']
_UUID_RE = re.compile(
    r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}'
    r'-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
)
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
try:
    _STARTUPINFO = subprocess.STARTUPINFO()
    _STARTUPINFO.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    _STARTUPINFO.wShowWindow = 0
except Exception:
    _STARTUPINFO = None


def find_waypoint_on_drives():
    """Return the DJI waypoint folder on a fixed/removable drive, if present."""
    rel = os.path.join(*_RC_REL_PARTS)
    roots = []
    if sys.platform == 'win32':
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            bitmask = k32.GetLogicalDrives()
            for index in range(26):
                if not (bitmask >> index) & 1:
                    continue
                root = chr(ord('A') + index) + ':\\'
                if k32.GetDriveTypeW(ctypes.c_wchar_p(root)) in (2, 3):
                    roots.append(root)
        except Exception:
            import string
            roots = [letter + ':\\' for letter in string.ascii_uppercase
                     if os.path.isdir(letter + ':\\')]
    elif sys.platform == 'linux':
        gvfs = os.path.join(
            os.getenv('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'), 'gvfs')
        try:
            for name in os.listdir(gvfs):
                if not name.startswith('mtp:'):
                    continue
                device = os.path.join(gvfs, name)
                try:
                    roots.extend(os.path.join(device, child)
                                 for child in os.listdir(device))
                except OSError:
                    continue
        except OSError:
            pass
    for root in roots:
        candidate = os.path.join(root, rel)
        try:
            if os.path.isdir(candidate):
                return candidate
        except (OSError, ValueError):
            continue
    return None


def list_missions_from_dir(waypoint_dir):
    """Return (status, missions) for a filesystem DJI waypoint folder."""
    try:
        if not os.path.isdir(waypoint_dir):
            return 'error', []
        preview_dir = os.path.join(waypoint_dir, 'map_preview')
        has_preview = os.path.isdir(preview_dir)
        preview = ({name for name in os.listdir(preview_dir)
                    if os.path.isdir(os.path.join(preview_dir, name))}
                   if has_preview else set())
        missions = []
        for uuid in os.listdir(waypoint_dir):
            folder = os.path.join(waypoint_dir, uuid)
            if not (os.path.isdir(folder) and _UUID_RE.match(uuid)):
                continue
            if has_preview and uuid not in preview:
                continue
            kmz = os.path.join(folder, uuid + '.kmz')
            metadata = _read_kmz_meta(kmz) if os.path.exists(kmz) else (0, 0, [])
            missions.append(_mission(uuid, *metadata))
        missions.sort(key=lambda item: item['create_ms'] or 0, reverse=True)
        return ('ok' if missions else 'no_mission'), missions
    except Exception:
        return 'error', []


def _mission(uuid, create_ms, waypoint_count, waypoints):
    return {
        'uuid': uuid,
        'create_ms': create_ms,
        'date_str': _format_time(create_ms),
        'n_wp': waypoint_count,
        'waypoints': waypoints,
    }


def _read_kmz_meta(kmz_path):
    try:
        with zipfile.ZipFile(kmz_path) as archive:
            template = archive.read('wpmz/template.kml').decode('utf-8', 'replace')
            try:
                waylines = archive.read('wpmz/waylines.wpml').decode('utf-8', 'replace')
            except KeyError:
                waylines = ''
        match = re.search(r'<wpml:createTime>(\d+)</wpml:createTime>', template)
        create_ms = int(match.group(1)) if match else 0
        waypoint_count = len(re.findall(r'<wpml:index>', waylines))
        waypoints = [
            (float(longitude), float(latitude))
            for longitude, latitude in re.findall(
                r'<coordinates>\s*(-?\d+\.?\d*)\s*,\s*(-?\d+\.?\d*)', waylines)
        ]
        return create_ms, waypoint_count, waypoints
    except Exception:
        return 0, 0, []


def _format_time(create_ms):
    if not create_ms:
        return 'unknown date'
    try:
        return datetime.datetime.fromtimestamp(
            create_ms / 1000).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return 'unknown date'


def _powershell():
    return os.path.join(
        os.environ.get('SystemRoot', r'C:\Windows'),
        r'System32\WindowsPowerShell\v1.0\powershell.exe')


def _run(script, *, timeout):
    temp_dir = tempfile.mkdtemp(prefix='flypath_')
    path = os.path.join(temp_dir, 'controller.ps1')
    try:
        with open(path, 'w', encoding='utf-8') as output:
            output.write(script(temp_dir))
        result = subprocess.run(  # nosec B603
            [_powershell(), '-NoProfile', '-NonInteractive', '-STA',
             '-ExecutionPolicy', 'Bypass', '-File', path],
            capture_output=True, text=True, timeout=timeout,
            creationflags=_NO_WINDOW, startupinfo=_STARTUPINFO)
        return result, temp_dir
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


# Exit codes of the DJI Pilot 2 controller copy (send_to_pilot2_download).
PILOT2_OK = 0
PILOT2_NO_DEVICE = 30
PILOT2_NO_DOWNLOAD = 31
PILOT2_NAME_TAKEN = 32


def _ps_text(text):
    return text.replace('/', '\\').replace("'", "''")


def send_to_pilot2_download(files, copy_helper, *, timeout=90):
    """Copy KMZ files to the Download folder of a DJI Pilot 2 controller (RC
    Plus, RC Pro Enterprise) connected over USB, for import in Pilot 2.

    `files` is [(file name, local path)]; `copy_helper` is the PowerShell
    prelude that defines [FlyPathIFO.Op]::CopyTo. Nothing is copied if any of
    the names is already in Download. Returns (exit code, stdout, stderr); the
    code is one of the PILOT2_* values, -1 on a timeout, or None where USB
    copying is not available (neither Windows nor Linux)."""
    # Linux reaches the controller through its own MTP service (KIO or gvfs):
    # see the "Direct MTP access" section at the end of this module.
    if sys.platform.startswith('linux'):
        return _mtp_send_to_pilot2_download(files, timeout=timeout)
    if sys.platform != 'win32':
        return None, '', 'Copying to the controller over USB needs Windows or Linux.'
    # Windows: WPD first (mtp-access branch). Its answer stands, except when
    # it found no controller or no Download folder: WPD may be disabled or
    # see the device differently, so PowerShell, below, gets its own try.
    code, stdout, stderr = _mtp_send_to_pilot2_download(files, timeout=timeout)
    if code not in (PILOT2_NO_DEVICE, PILOT2_NO_DOWNLOAD):
        return code, stdout, stderr
    # "+= ,@(...)" keeps each file as its own entry, even when there is one.
    listing = ''.join(f"$files += ,@('{_ps_text(name)}', '{_ps_text(name[:-4])}', '{_ps_text(path)}')\n"
                      for name, path in files)
    script = (
        copy_helper +
        "$shell = New-Object -ComObject Shell.Application\n"
        "$pc = $shell.Namespace(17)\n"
        "$device = $null\n"
        "foreach ($i in $pc.Items()) { if ($i.Name -match 'RC PLUS' -or $i.Name -match 'RC Pro Enterprise') { $device = $i; break } }\n"
        f"if (-not $device) {{ exit {PILOT2_NO_DEVICE} }}\n"
        "$storage = ($device.GetFolder.Items() | Select-Object -First 1)\n"
        f"if (-not $storage) {{ exit {PILOT2_NO_DOWNLOAD} }}\n"
        "$dl = $null\n"
        "foreach ($it in $storage.GetFolder.Items()) { if ($it.Name -ieq 'Download') { $dl = $it; break } }\n"
        f"if (-not $dl) {{ exit {PILOT2_NO_DOWNLOAD} }}\n"
        "$files = @()\n" + listing +
        "foreach ($m in $files) { foreach ($f in $dl.GetFolder.Items()) { if ($f.Name -ieq $m[0] -or $f.Name -ieq $m[1]) "
        f"{{ Write-Output $m[0]; exit {PILOT2_NAME_TAKEN} }} }} }}\n"
        "foreach ($m in $files) { $res = [FlyPathIFO.Op]::CopyTo($m[2], $dl, $m[0]); if ($res -ne 'OK') { Write-Error $res; exit 33 } }\n"
        "Write-Output 'OK'; exit 0\n"
    )
    try:
        result, temp_dir = _run(lambda _temp_dir: script, timeout=timeout)
    except subprocess.TimeoutExpired:
        return -1, '', 'timed out'
    shutil.rmtree(temp_dir, ignore_errors=True)
    return result.returncode, result.stdout, result.stderr


def list_shell_children(parts):
    """Return immediate child folder names for an RC browser path."""
    if sys.platform != 'win32':
        if not parts:
            roots = ['/\0System Root', os.path.expanduser('~') + '\0Home']
            gvfs = os.path.join(
                os.getenv('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'), 'gvfs')
            try:
                roots.extend(os.path.join(gvfs, name) + '\0' + name
                             for name in os.listdir(gvfs))
            except OSError:
                pass
            # MTP devices that have no folder on disk (KIO, or gvfs without
            # its FUSE mount) are added as roots named by their MTP URL.
            if sys.platform.startswith('linux'):
                roots.extend(_mtp_browser_roots(
                    {root.partition('\0')[0] for root in roots}))
            return roots
        # Below an MTP root, folders are listed through the MTP client.
        if is_mtp_url(parts[0]):
            return _mtp_browser_children(parts)
        path = os.path.join(*parts)
        try:
            return [name for name in sorted(os.listdir(path))
                    if os.path.isdir(os.path.join(path, name))]
        except OSError:
            return []
    try:
        result, temp_dir = _run(
            lambda _temp: _shell_children_script(parts), timeout=40)
        return [line[2:] for line in result.stdout.splitlines()
                if line.startswith('D|')]
    except Exception:
        return []
    finally:
        if 'temp_dir' in locals():
            shutil.rmtree(temp_dir, ignore_errors=True)


def _shell_children_script(parts):
    escaped = ', '.join("'" + part.replace("'", "''") + "'" for part in parts)
    return (
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        '$shell = New-Object -ComObject Shell.Application\n'
        "$folder = $shell.Namespace('::{20D04FE0-3AEA-1069-A2D8-08002B30309D}')\n"
        '$parts = @(' + escaped + ')\n'
        'foreach ($p in $parts) {\n'
        '    $hit = $null\n'
        '    foreach ($i in $folder.Items()) { if ($i.Name -eq $p) { $hit = $i; break } }\n'
        '    if (-not $hit) { exit 1 }\n'
        '    $folder = $hit.GetFolder\n'
        '    if (-not $folder) { exit 1 }\n'
        '}\n'
        'foreach ($i in $folder.Items()) {\n'
        '    if ($i.IsFolder) { Write-Output ("D|" + $i.Name) }\n'
        '}\n'
    )


def list_missions_at_path(parts):
    """Return (status, missions) for a selected waypoint folder."""
    if sys.platform != 'win32':
        # A folder picked below an MTP root is read through the MTP client.
        if is_mtp_url(parts[0]):
            return _mtp_missions_at_location(_mtp_join(parts))
        return list_missions_from_dir(os.path.join(*parts))
    try:
        result, temp_dir = _run(
            lambda temp: _missions_at_path_script(parts, temp), timeout=120)
        if result.returncode != 0:
            return 'error', []
        uuids = [line[len('UUID='):].strip()
                 for line in result.stdout.splitlines() if line.startswith('UUID=')]
        missions = [_mission(uuid, *_read_kmz_meta(
            os.path.join(temp_dir, uuid + '.kmz'))) for uuid in uuids]
        missions.sort(key=lambda item: item['create_ms'] or 0, reverse=True)
        return ('ok' if missions else 'no_mission'), missions
    except Exception:
        return 'error', []
    finally:
        if 'temp_dir' in locals():
            shutil.rmtree(temp_dir, ignore_errors=True)


def _missions_at_path_script(parts, temp_dir):
    escaped = ', '.join("'" + part.replace("'", "''") + "'" for part in parts)
    destination = temp_dir.replace("'", "''")
    return (
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        '$shell = New-Object -ComObject Shell.Application\n'
        "$folder = $shell.Namespace('::{20D04FE0-3AEA-1069-A2D8-08002B30309D}')\n"
        '$uuidPattern = "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-'
        '[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"\n'
        "$dest = $shell.Namespace('" + destination + "')\n"
        '$parts = @(' + escaped + ')\n'
        'foreach ($p in $parts) {\n'
        '    $hit = $null\n'
        '    foreach ($i in $folder.Items()) { if ($i.Name -eq $p) { $hit = $i; break } }\n'
        '    if (-not $hit) { exit 1 }\n'
        '    $folder = $hit.GetFolder\n'
        '    if (-not $folder) { exit 1 }\n'
        '}\n'
        '$wp = $folder\n'
        '$preview = @{}; $hasPreview = $false\n'
        'foreach ($c in $wp.Items()) {\n'
        "    if ($c.IsFolder -and $c.Name -eq 'map_preview') {\n"
        '        $mpf = $c.GetFolder\n'
        '        if ($mpf) { $hasPreview = $true; foreach ($pv in $mpf.Items()) { if ($pv.IsFolder) { $preview[$pv.Name] = $true } } }\n'
        '    }\n'
        '}\n'
        'foreach ($item in $wp.Items()) {\n'
        '    if ($item.IsFolder -and $item.Name -match $uuidPattern) {\n'
        '        if ($hasPreview -and -not $preview.ContainsKey($item.Name)) { continue }\n'
        "        Write-Output ('UUID=' + $item.Name)\n"
        '        $mf = $item.GetFolder\n'
        '        foreach ($f in $mf.Items()) {\n'
        '            if (-not $f.IsFolder) { $dest.CopyHere($f, 0x10); Start-Sleep -Milliseconds 1500 }\n'
        '        }\n'
        '    }\n'
        '}\n'
        'exit 0\n'
    )


def list_rc_missions():
    """Return status, waypoint path, missions, and detail for an MTP controller."""
    # Linux scans the USB devices through its MTP service (KIO or gvfs).
    if sys.platform.startswith('linux'):
        return _mtp_rc_missions()
    if sys.platform != 'win32':
        return 'not_connected', None, [], ''
    # Windows: WPD first (mtp-access branch). A waypoint folder found by WPD,
    # with or without missions, is the answer. Anything else (WPD disabled,
    # no device, no waypoint folder, a read error) gets a second opinion from
    # the original PowerShell scan below.
    status, location, missions, detail = _mtp_rc_missions()
    if status == 'ok' or (status == 'no_mission' and location):
        return status, location, missions, detail
    try:
        result, temp_dir = _run(_rc_list_script, timeout=120)
    except subprocess.TimeoutExpired:
        return 'error', None, [], 'Timed out while reading the RC.'
    except Exception as exc:
        return 'error', None, [], f'PowerShell error: {exc}'
    try:
        if result.returncode == _RC_EXIT_DEVICE_NO_WP:
            return 'no_mission', None, [], ''
        if result.returncode == _RC_EXIT_NONE:
            return 'not_connected', None, [], ''
        if result.returncode != _RC_EXIT_FOUND:
            return ('error', None, [],
                    result.stderr.strip() or f'Scan failed (exit {result.returncode}).')
        waypoint_path = None
        uuids = []
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.startswith('PATH='):
                waypoint_path = line[len('PATH='):]
            elif line.startswith('UUID='):
                uuids.append(line[len('UUID='):])
        missions = [_mission(uuid, *_read_kmz_meta(
            os.path.join(temp_dir, uuid + '.kmz'))) for uuid in uuids]
        missions.sort(key=lambda item: item['create_ms'] or 0, reverse=True)
        if not missions:
            return 'no_mission', waypoint_path, [], ''
        return 'ok', waypoint_path, missions, ''
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _rc_list_script(temp_dir):
    relative = ', '.join("'" + part + "'" for part in _RC_REL_PARTS)
    joined = '\\'.join(_RC_REL_PARTS)
    destination = temp_dir.replace("'", "''")
    return (
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        '$shell = New-Object -ComObject Shell.Application\n'
        "$thisPC = $shell.Namespace('::{20D04FE0-3AEA-1069-A2D8-08002B30309D}')\n"
        '$rel = @(' + relative + ')\n'
        '$uuidPattern = "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-'
        '[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"\n'
        "$dest = $shell.Namespace('" + destination + "')\n"
        '$deviceSeen = $false\n'
        'function Nav($folder, $parts) {\n'
        '    foreach ($part in $parts) {\n'
        '        $hit = $null\n'
        '        foreach ($item in $folder.Items()) {\n'
        '            if ($item.Name -eq $part) { $hit = $item; break }\n'
        '        }\n'
        '        if (-not $hit) { return $null }\n'
        '        $nf = $hit.GetFolder\n'
        '        if (-not $nf) { return $null }\n'
        '        $folder = $nf\n'
        '    }\n'
        '    return $folder\n'
        '}\n'
        'foreach ($device in $thisPC.Items()) {\n'
        '    if (-not $device.IsFolder) { continue }\n'
        "    if ($device.Path -match '^[A-Za-z]:\\\\?$') { continue }\n"
        '    $devFolder = $device.GetFolder\n'
        '    if (-not $devFolder) { continue }\n'
        "    if ($device.Name -match 'DJI|RC') { $deviceSeen = $true }\n"
        '    $roots = New-Object System.Collections.ArrayList\n'
        '    [void]$roots.Add(@($device.Name, $devFolder))\n'
        '    foreach ($vol in $devFolder.Items()) {\n'
        '        if ($vol.IsFolder) {\n'
        '            $vf = $vol.GetFolder\n'
        '            if ($vf) { [void]$roots.Add(@(($device.Name + "\\" + $vol.Name), $vf)) }\n'
        '        }\n'
        '    }\n'
        '    foreach ($root in $roots) {\n'
        '        $wp = Nav $root[1] $rel\n'
        '        if ($wp) {\n'
        '            $deviceSeen = $true\n'
        "            Write-Output ('PATH=' + $root[0] + '\\" + joined + "')\n"
        '            $preview = @{}\n'
        '            $hasPreviewDir = $false\n'
        '            $mp = $null\n'
        "            foreach ($c in $wp.Items()) { if ($c.IsFolder -and $c.Name -eq 'map_preview') { $mp = $c; break } }\n"
        '            if ($mp) {\n'
        '                $mpf = $mp.GetFolder\n'
        '                if ($mpf) {\n'
        '                    $hasPreviewDir = $true\n'
        '                    foreach ($pv in $mpf.Items()) { if ($pv.IsFolder) { $preview[$pv.Name] = $true } }\n'
        '                }\n'
        '            }\n'
        '            foreach ($item in $wp.Items()) {\n'
        '                if ($item.IsFolder -and $item.Name -match $uuidPattern) {\n'
        '                    if ($hasPreviewDir -and -not $preview.ContainsKey($item.Name)) { continue }\n'
        "                    Write-Output ('UUID=' + $item.Name)\n"
        '                    $mf = $item.GetFolder\n'
        '                    foreach ($f in $mf.Items()) {\n'
        '                        if (-not $f.IsFolder) {\n'
        '                            $dest.CopyHere($f, 0x10)\n'
        '                            Start-Sleep -Milliseconds 1500\n'
        '                        }\n'
        '                    }\n'
        '                }\n'
        '            }\n'
        f'            exit {_RC_EXIT_FOUND}\n'
        '        }\n'
        '    }\n'
        '}\n'
        f'if ($deviceSeen) {{ exit {_RC_EXIT_DEVICE_NO_WP} }}\n'
        f'exit {_RC_EXIT_NONE}\n'
    )


# ══════════════════════════════════════════════════════════════════════════
# Direct MTP access (branch mtp-access)
# ══════════════════════════════════════════════════════════════════════════
#
# Why this section exists
# -----------------------
# A DJI RC is an Android device. Plugged in over USB it does not show up as a
# drive: it speaks MTP (Media Transfer Protocol), which only lets a computer
# list, read, create and delete whole files. The original FlyPath reaches it
# on Windows only, by driving the Windows Shell from PowerShell (see the
# _rc_list_script / _missions_at_path_script functions above and
# _copy_kmz_to_mtp in flypath_dialog.py).
#
# This section reaches the RC through an MTP *client* object instead. Two
# client libraries ship in extra_packages/ and share one public interface:
#
#   * extra_packages/mtp_access_kio_gvfs  (Linux)
#       backend 'kio'  : KDE Plasma, through the `kioclient` command
#       backend 'gvfs' : GNOME, XFCE, ..., through the `gio` command or the
#                        gvfs FUSE mount under /run/user/<uid>/gvfs
#   * extra_packages/mtp_access_windows   (Windows)
#       backend 'wpd'  : the Windows Portable Devices COM API, in ctypes
#
# The interface used here is:
#   client.backend                           -> 'kio' | 'gvfs' | 'wpd'
#   client.list_devices()                    -> [device id, ...]
#   client.get_display_name(device)          -> human readable name
#   client.list_folder(device, path)         -> [entry name, ...] ([] if missing)
#   client.stat(device, path)                -> (is_dir, size, mtime) or None
#   client.copy_from_device_to_exact(device, path, local path)
#   client.close()                           -> releases the device
#   client.copy_to_device(local, device, path, overwrite)   ('wpd' only)
#
# On Linux, writing goes through the kioclient / gio commands rather than the
# client library (see _mtp_upload); on Windows, through copy_to_device.
#
# Windows: WPD first, PowerShell as the fallback
# ----------------------------------------------
# On Windows, every MTP operation first tries WPD and, when WPD is not
# available or does not find the RC, falls back to the original PowerShell
# code, which is left as it was:
#   * Detect RC (list_rc_missions) and Send to DJI RC Plus
#     (send_to_pilot2_download) fall back here, in this module;
#   * Send to DJI RC falls back in flypath_dialog.py (_copy_kmz_to_mtp),
#     with the same folder written as a Windows Shell path
#     (shell_path_for_location);
#   * Locate… keeps the PowerShell folder browser: its paths are Windows
#     Shell paths, copied with PowerShell as before.
#
# WPD calls Windows directly from inside QGIS. If one of them crashed QGIS (a
# wrong function signature cannot be caught as a Python error), FlyPath must
# not crash again at every Detect RC. So each WPD session first writes a
# marker file, removed when the session ends, even on error. A marker still
# there when FlyPath starts a session means the last one never ended: QGIS
# stopped in the middle, and WPD is then left aside for PowerShell (see
# _wpd_disabled). The environment variable FLYPATH_MTP chooses explicitly:
# FLYPATH_MTP=powershell never uses WPD; FLYPATH_MTP=wpd always does, even
# after a crash (for testing). It can be set in QGIS, Settings > Options >
# System > Environment.
#
# Locations
# ---------
# The rest of FlyPath identifies the RC's waypoint folder by a single string,
# self._rc_waypoint_path in the dialog, which it shows to the pilot and later
# hands back to replace_controller(). For MTP, that string is a "location"
# that says both how to reach the device and where the folder is on it:
#
#   mtp:/<device>/<storage>/Android/...           KIO        (backend 'kio')
#   mtp://<host>/<storage>/Android/...            gio        (backend 'gvfs')
#   /run/user/<uid>/gvfs/mtp:host=<host>/...      gvfs FUSE  (backend 'gvfs')
#   wpd:/<device>/<storage>/Android/...           WPD        (backend 'wpd')
#
# The first two are the URLs that kioclient and gio understand themselves,
# so they can be shown to the pilot and passed to those tools unchanged. The
# third one is an ordinary folder for reading, but it is still an MTP device
# underneath: FlyPath must never write into it with ordinary file calls
# (see is_mtp_path and _mtp_upload). The fourth one is FlyPath's own: WPD has
# no URLs; the device is named by its Windows name ("DJI RC 2").
#
# Every function below only uses Python, no Qt: this module stays importable
# and testable without QGIS, with Qt 5 or Qt 6 alike.

# A folder inside a gvfs MTP FUSE mount. gvfs uses the folder name
# "mtp:host=..." (GNOME) or "mtp:[usb:003,022]" and similar, under either
# .../gvfs/ (GNOME, Ubuntu) or .../gvfsd/ (XFCE and some other desktops).
_GVFS_MTP_RE = re.compile(r'/gvfsd?/mtp[^/]*(/|$)')

# A device whose name looks like a DJI controller. Only used to tell "an RC is
# connected but has no DJI Fly waypoint folder" (no_mission) from "no RC at
# all" (not_connected). The Windows PowerShell code matches 'DJI|RC' without
# case, which also matches words such as "Source"; here "RC" must be a word.
_RC_DEVICE_RE = re.compile(r'DJI|\bRC\b')

# A DJI Pilot 2 controller (enterprise drones), as matched by the Windows
# PowerShell code in send_to_pilot2_download: "DJI RC Plus", "DJI RC Plus 2",
# "DJI RC Pro Enterprise". Case is ignored, as PowerShell's -match does.
_PILOT2_DEVICE_RE = re.compile(r'RC PLUS|RC Pro Enterprise', re.IGNORECASE)

# Seconds one kioclient / gio copy may take before FlyPath gives up. A KMZ is
# a few hundred kilobytes, so this is only reached when the RC stopped
# answering (cable pulled, RC locked or asleep).
_MTP_COPY_TIMEOUT = 120

# Location prefixes, longest first so 'mtp://' is never taken for 'mtp:/'.
# Each maps to the client backend that can reach such a location.
_LOCATION_SCHEMES = (
    ('mtp://', 'gvfs'),     # gio URI: mtp://<host>/<path>
    ('mtp:/', 'kio'),       # KIO URL: mtp:/<device name>/<path>
    ('wpd:/', 'wpd'),       # FlyPath's WPD location: wpd:/<device name>/<path>
)

# Marker file of a WPD session in progress (see "WPD first, PowerShell as the
# fallback" above). In the temporary folder: it only has to outlive a crash.
_WPD_SESSION_MARKER = os.path.join(tempfile.gettempdir(), 'flypath-wpd-session')


# ── Locations ─────────────────────────────────────────────────────────────

def is_mtp_url(location):
    """Return True when `location` is an MTP location written as a URL (KIO
    'mtp:/...', gio 'mtp://...', WPD 'wpd:/...') rather than a path on disk.

    Such a location cannot be opened with os or open(): it is only reachable
    through the MTP client that understands it."""
    return isinstance(location, str) and any(
        location.startswith(prefix) for prefix, _backend in _LOCATION_SCHEMES)


def is_mtp_path(location):
    """Return True when `location` is on an MTP device.

    That is an MTP URL (see is_mtp_url), or a folder inside a gvfs MTP FUSE
    mount. The second kind looks like a normal folder and can be read like
    one, but MTP cannot rewrite a file in place: writing a KMZ there with
    ordinary file calls fails or corrupts it. The dialog uses this test to
    send such folders through the MTP copier instead (see _export_rc)."""
    if not location:
        return False
    return is_mtp_url(location) or bool(_GVFS_MTP_RE.search(location))


def _mtp_join(parts):
    """Join the parts of a folder-browser path whose first part is an MTP URL.

    The Locate… browser keeps a path as a list: [root, child, child, ...].
    For an MTP device the root is the device URL ('mtp:/DJI RC 2' or
    'mtp://host/'). os.path.join would work on Linux but not on Windows,
    where it would insert backslashes, so the parts are joined with '/'.

    Example: ['mtp://host/', 'Internal shared storage', 'Android']
             -> 'mtp://host/Internal shared storage/Android'"""
    rest = '/'.join(part.strip('/') for part in parts[1:] if part.strip('/'))
    return parts[0].rstrip('/') + '/' + rest if rest else parts[0]


def _split_location(location):
    """Split an MTP URL into (backend, device id, path on the device).

    The device id is the one the MTP client uses in its own calls:
      'mtp:/DJI RC 2/Internal shared storage/Android'
          -> ('kio', 'DJI RC 2', 'Internal shared storage/Android')
      'mtp://[usb:003,022]/Internal shared storage'
          -> ('gvfs', 'mtp://[usb:003,022]/', 'Internal shared storage')
      'wpd:/DJI RC 2/Internal shared storage'
          -> ('wpd', 'DJI RC 2', 'Internal shared storage')

    The path never starts or ends with '/'. Raises ValueError for anything
    that is not an MTP URL."""
    for prefix, backend in _LOCATION_SCHEMES:
        if not location.startswith(prefix):
            continue
        rest = location[len(prefix):]
        if backend == 'gvfs':
            # gio identifies the device by its whole root URI, trailing slash
            # included: that is what MTPClient.list_devices() returns.
            host, _, relative = rest.partition('/')
            return backend, prefix + host + '/', relative.strip('/')
        # KIO and WPD identify the device by its bare name, the first segment.
        device, _, relative = rest.lstrip('/').partition('/')
        return backend, device, relative.strip('/')
    raise ValueError(f'Not an MTP location: {location!r}')


def _mtp_location(client, device, relative):
    """Build the location of `relative` on `device`, for this client's backend.

    This is the inverse of _split_location for MTP URLs. For a gvfs device
    reached through its FUSE mount, MTPClient.list_devices() returns the
    mount folder itself, so the location is an ordinary path on disk."""
    relative = relative.strip('/')
    if client.backend in ('kio', 'wpd'):
        prefix = 'mtp:/' if client.backend == 'kio' else 'wpd:/'
        return prefix + device + ('/' + relative if relative else '')
    if device.startswith('mtp://'):
        return device.rstrip('/') + '/' + relative
    return os.path.join(device, relative) if relative else device


def shell_path_for_location(location):
    """The Windows Shell path of a WPD location, for the PowerShell fallback.

    WPD and the Windows Shell ("This PC") name the device and its folders the
    same way, so 'wpd:/DJI RC 2/Internal shared storage/Android/...' is
    'DJI RC 2\\Internal shared storage\\Android\\...' for the PowerShell copy
    in flypath_dialog.py. Returns None for any other location."""
    if not (isinstance(location, str) and location.startswith('wpd:/')):
        return None
    _backend, device, relative = _split_location(location)
    return '\\'.join([device] + [part for part in relative.split('/') if part])


def _is_fuse_device(client, device):
    """True for a gvfs device reached through its FUSE mount folder.

    Such a device is read with ordinary file calls (faster and simpler than
    one gio command per entry); only writing goes through gio."""
    return client.backend == 'gvfs' and not device.startswith('mtp://')


# ── The MTP client ────────────────────────────────────────────────────────

def _wpd_disabled():
    """Why WPD must not be used on Windows now, or None when it may be.

    FLYPATH_MTP=powershell / =wpd decide explicitly; otherwise a session
    marker left behind means the last WPD session crashed QGIS."""
    choice = os.environ.get('FLYPATH_MTP', '').strip().lower()
    if choice == 'powershell':
        return 'FLYPATH_MTP=powershell'
    if choice == 'wpd':
        return None
    if os.path.exists(_WPD_SESSION_MARKER):
        return ('the last WPD session did not end (QGIS stopped during it); '
                f'delete {_WPD_SESSION_MARKER} or set FLYPATH_MTP=wpd to use WPD again')
    return None


def _mtp_module():
    """Import and return the MTP client library for this system, or None.

    Linux: mtp_access_kio_gvfs. Windows: mtp_access_windows, unless WPD is
    disabled (_wpd_disabled), in which case FlyPath uses PowerShell only.

    The libraries are plain modules in folders without __init__.py: inside
    the plugin package they are imported as namespace sub-packages
    (FlyPath.extra_packages....); the second import covers the tests and
    tools that import FlyPath modules as top-level modules from the
    repository folder. The import is done here, on first use, rather than at
    the top of the file, so that loading FlyPath never pays for it, and a
    system without the library still loads FlyPath."""
    if sys.platform.startswith('linux'):
        try:
            from .extra_packages.mtp_access_kio_gvfs import mtp_access_kio_gvfs as module
        except ImportError:
            try:
                from extra_packages.mtp_access_kio_gvfs import mtp_access_kio_gvfs as module
            except ImportError:
                return None
        return module
    if sys.platform == 'win32' and _wpd_disabled() is None:
        try:
            from .extra_packages.mtp_access_windows import mtp_access_windows as module
        except ImportError:
            try:
                from extra_packages.mtp_access_windows import mtp_access_windows as module
            except ImportError:
                return None
        return module
    return None


def _mtp_client():
    """Return a new MTP client, or None when there is no MTP service / device.

    A new client is made for every operation rather than kept: it is cheap,
    and a kept client would go stale when the pilot unplugs the RC, switches
    desktop session, or plugs in another RC.

    MTPClient() raises RuntimeError when there is nothing to talk to (no kiod
    and no gvfsd-mtp on Linux, no WPD device on Windows), and OSError when the
    system refuses (a WPD failure is an OSError): for FlyPath, the same as
    no RC connected."""
    module = _mtp_module()
    if module is None:
        return None
    try:
        return module.MTPClient()
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return None


class _MtpSession:
    """One MTP operation: `with _MtpSession() as client:` gives a client, or
    None, and always ends the session properly.

    On Windows the session is also the crash guard: the marker file is
    written before the first WPD call (MTPClient() already calls Windows) and
    removed after the last one, also when Python raised an error. Only a
    crash of the whole QGIS process leaves it behind."""

    def __init__(self):
        self.client = None
        self.guarded = sys.platform == 'win32' and _wpd_disabled() is None

    def __enter__(self):
        if self.guarded:
            try:
                with open(_WPD_SESSION_MARKER, 'w', encoding='utf-8') as marker:
                    marker.write('FlyPath WPD session in progress\n')
            except OSError:
                pass        # no marker: still usable, only without the guard
        self.client = _mtp_client()
        return self.client

    def __exit__(self, *_exc):
        try:
            close = getattr(self.client, 'close', None)
            if close is not None:
                close()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass            # the device went away: nothing left to release
        finally:
            if self.guarded:
                try:
                    os.remove(_WPD_SESSION_MARKER)
                except OSError:
                    pass
        return False        # never hide the error of the operation itself


def _device_name(client, device):
    """The device's human readable name ("DJI RC 2"), or its id on failure."""
    try:
        return client.get_display_name(device) or device
    except (OSError, subprocess.SubprocessError):
        return device


def _list(client, device, relative):
    """Names in a folder of the device; [] when it is missing or unreadable.

    MTPClient.list_folder already returns [] for a missing folder; this
    wrapper also turns a failing call (RC unplugged mid-scan) into [], so a
    scan never stops on one unreadable folder."""
    try:
        return client.list_folder(device, relative.strip('/'))
    except (OSError, KeyError, subprocess.SubprocessError):
        return []


def _is_folder(client, device, relative):
    """True when `relative` is a folder on the device (False when unknown)."""
    try:
        info = client.stat(device, relative.strip('/'))
    except (OSError, KeyError, subprocess.SubprocessError):
        return False
    return bool(info and info[0])


# ── Detect RC ─────────────────────────────────────────────────────────────

def _mtp_rc_missions():
    """Find the DJI Fly waypoint folder on a connected MTP device and list its
    missions: the MTP counterpart of the PowerShell scan in list_rc_missions.

    Returns (status, location, missions, detail), as list_rc_missions does:
      ('ok', location, missions, '')       the folder holds missions
      ('no_mission', location, [], '')     the folder exists but is empty
      ('no_mission', None, [], '')         an RC is connected, but DJI Fly has
                                           no waypoint folder on it yet
      ('not_connected', None, [], '')      no MTP device looks like an RC
      ('error', location|None, [], text)   the device could not be read

    The waypoint folder is <storage>/Android/data/dji.go.v5/files/waypoint.
    The storage is named by the RC in its own language ("Internal shared
    storage", "Stockage interne partagé", ...), so every storage is tried
    rather than a fixed name; the device root is tried first, as the
    PowerShell scan does, for devices that expose no storage level."""
    with _MtpSession() as client:
        if client is None:
            return 'not_connected', None, [], ''
        parent = '/'.join(_RC_REL_PARTS[:-1])      # Android/data/dji.go.v5/files
        leaf = _RC_REL_PARTS[-1]                   # waypoint
        device_seen = False
        try:
            devices = client.list_devices()
        except (OSError, subprocess.SubprocessError) as exc:
            return 'error', None, [], f'Could not list the USB devices: {exc}'
        for device in devices:
            if _RC_DEVICE_RE.search(_device_name(client, device)):
                device_seen = True
            for storage in [''] + _list(client, device, ''):
                base = (storage + '/' + parent) if storage else parent
                # Listing the parent tells "no waypoint folder" apart from "an
                # empty waypoint folder": listing the waypoint folder itself
                # returns [] in both cases.
                if leaf not in _list(client, device, base):
                    continue
                relative = base + '/' + leaf
                location = _mtp_location(client, device, relative)
                status, missions = _mtp_missions_at(client, device, relative)
                if status == 'error':
                    return 'error', location, [], 'Could not read the missions on the RC.'
                if not missions:
                    return 'no_mission', location, [], ''
                return 'ok', location, missions, ''
        return ('no_mission' if device_seen else 'not_connected'), None, [], ''


def _mtp_missions_at_location(location):
    """Return (status, missions) for the waypoint folder at an MTP URL.

    Used by Locate… once the pilot picked a folder in the browser. 'error' is
    returned when no MTP client of the URL's backend is available any more,
    for instance when the RC was unplugged after browsing."""
    backend, device, relative = _split_location(location)
    with _MtpSession() as client:
        if client is None or client.backend != backend:
            return 'error', []
        return _mtp_missions_at(client, device, relative)


def _mtp_missions_at(client, device, relative):
    """Return (status, missions) for a waypoint folder on an MTP device.

    Mirrors list_missions_from_dir and the PowerShell scan:
      * a mission is a sub-folder named by a UUID, holding <uuid>.kmz;
      * when a map_preview folder exists, DJI Fly only shows the missions
        that also have a folder there: the others are leftovers DJI Fly no
        longer lists, which FlyPath must not offer to replace;
      * each mission's date and waypoints come from its KMZ (_read_kmz_meta),
        so the KMZ is copied to a temporary folder, read, then deleted.
    Missions are sorted newest first. A KMZ that cannot be copied still lists
    its mission, with an unknown date and no waypoints, as on Windows."""
    if _is_fuse_device(client, device):
        # A gvfs FUSE mount reads like any folder: reuse the disk code.
        return list_missions_from_dir(os.path.join(device, relative))
    entries = _list(client, device, relative)
    preview = (set(_list(client, device, relative + '/map_preview'))
               if 'map_preview' in entries else None)
    temp_dir = tempfile.mkdtemp(prefix='flypath_')
    try:
        missions = []
        for uuid in entries:
            if not _UUID_RE.match(uuid) or (preview is not None and uuid not in preview):
                continue
            kmz = os.path.join(temp_dir, uuid + '.kmz')
            try:
                client.copy_from_device_to_exact(
                    device, f'{relative}/{uuid}/{uuid}.kmz', kmz)
            except (OSError, subprocess.SubprocessError):
                pass            # listed below with unknown date and waypoints
            metadata = _read_kmz_meta(kmz) if os.path.exists(kmz) else (0, 0, [])
            missions.append(_mission(uuid, *metadata))
        missions.sort(key=lambda item: item['create_ms'] or 0, reverse=True)
        return ('ok' if missions else 'no_mission'), missions
    except Exception:
        return 'error', []
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


# ── Locate… (folder browser, Linux) ───────────────────────────────────────

def _mtp_browser_roots(known):
    """Top-level entries for the MTP devices, for the Locate… browser.

    Each entry is '<location>\\0<label>', the format _RcFolderBrowser reads:
    the location becomes the first part of the browser path, the label is
    what the pilot sees ("DJI RC 2 (USB)"). `known` holds the locations the
    browser already shows (the gvfs folder lists FUSE mounts itself), so a
    device never appears twice."""
    with _MtpSession() as client:
        if client is None:
            return []
        try:
            devices = client.list_devices()
        except (OSError, subprocess.SubprocessError):
            return []
        roots = []
        for device in devices:
            location = _mtp_location(client, device, '')
            if location not in known:
                roots.append(location + '\0' + _device_name(client, device) + ' (USB)')
        return roots


def _mtp_browser_children(parts):
    """Child folders of an MTP URL, for the Locate… browser.

    Only folders are returned, sorted, hidden ones (".name") left out, like
    the disk browser. Telling folders from files costs one stat per entry
    (one kioclient or gio call each): a folder of the RC holds a few dozen
    entries at most along the waypoint path, so that stays quick."""
    backend, device, relative = _split_location(_mtp_join(parts))
    with _MtpSession() as client:
        if client is None or client.backend != backend:
            return []
        names = sorted(name for name in _list(client, device, relative)
                       if not name.startswith('.'))
        return [name for name in names
                if _is_folder(client, device, f'{relative}/{name}' if relative else name)]


# ── Writing to the device ─────────────────────────────────────────────────

def _mtp_upload(client, local_path, target, *, overwrite):
    """Copy one local file to `target`: an MTP URL, or a gvfs FUSE path.

    Returns None on success, or an error message for the pilot.

    WPD (Windows): the client library writes the file itself
    (MTPClient.copy_to_device), replacing an existing one safely when
    `overwrite` is set: new copy under a temporary name first, then the old
    file deleted, then the new one renamed.

    Linux: MTP has no "open this file for writing". A file can only be
    created whole, and an existing one must be deleted first. kioclient and
    gio both know how to do that on MTP, so FlyPath lets them do it:
      * KIO: `kioclient --noninteractive [--overwrite] copy SRC DST`.
        --noninteractive stops KDE from opening a dialog over QGIS (for
        instance "file already exists"); --overwrite then lets the copy
        replace the file instead of failing.
      * gvfs: `gio copy SRC DST`. gio replaces an existing file unless asked
        to prompt (-i), and accepts both an mtp:// URI and a path inside the
        FUSE mount: gvfs maps the path back to the device, so the copy goes
        through MTP and never through the FUSE file calls.
    The tool is looked up with shutil.which and run with an argument list
    (no shell), with a time limit so a stuck RC cannot freeze QGIS forever."""
    if client.backend == 'wpd':
        _backend, device, relative = _split_location(target)
        try:
            client.copy_to_device(local_path, device, relative, overwrite=overwrite)
        except (OSError, KeyError, ValueError) as exc:
            return f'Copy to the RC failed: {exc}'
        return None
    module = _mtp_module()
    if module is None:
        return 'The MTP module for this system is missing from the plugin.'
    kio = target.startswith('mtp:/') and not target.startswith('mtp://')
    tool = shutil.which(module.kio_client() if kio else 'gio')
    if not tool:
        return ('Neither kioclient nor gio was found: install KDE\'s kio-extras '
                'or GNOME\'s gvfs-backends for MTP.')
    if kio:
        command = [tool, '--noninteractive'] + (['--overwrite'] if overwrite else [])
        command += ['copy', local_path, target]
    else:
        command = [tool, 'copy', local_path, target]
    try:
        result = subprocess.run(  # nosec B603 - fixed tool, list arguments
            command, capture_output=True, text=True, timeout=_MTP_COPY_TIMEOUT)
    except subprocess.TimeoutExpired:
        return 'Copy to the RC timed out. Check the RC is still connected.'
    except OSError as exc:
        return f'Copy error: {exc}'
    if result.returncode != 0:
        return (f'Copy to the RC failed (exit {result.returncode}).\n'
                f'{(result.stderr or result.stdout).strip()}')
    return None


def _mtp_size(client, target):
    """Size in bytes of a file on the device, or None when it cannot be read.

    Used after an upload to check that the RC holds the whole file."""
    try:
        if is_mtp_url(target):
            _backend, device, relative = _split_location(target)
            info = client.stat(device, relative)
            return info[1] if info else None
        return os.path.getsize(target)
    except (OSError, KeyError, subprocess.SubprocessError, ValueError):
        return None


def copy_kmz_to_mtp(waypoint_path, uuid, kmz_path):
    """Replace <waypoint_path>/<uuid>/<uuid>.kmz on an MTP controller.

    This is the MTP counterpart of _copy_kmz_to_mtp's PowerShell copy in
    flypath_dialog.py, with the same contract, so mission_export's
    replace_controller can use either:
      returns (True, uuid) on success, or (False, message for the pilot).

    Steps:
      1. The mission folder <uuid> must already exist: FlyPath only replaces
         a mission DJI Fly made; it never creates one (DJI Fly would not
         list a folder it did not create, and the pilot could not fly it).
      2. The KMZ is copied over the old one (see _mtp_upload).
      3. The size on the RC is compared with the local file, to catch a copy
         cut short. When the size cannot be read, the copy's own success is
         trusted."""
    with _MtpSession() as client:
        if client is None:
            return False, ('No MTP service found. Connect the RC by USB, allow file '
                           'transfer on it, and press Detect RC again.')
        folder = waypoint_path.rstrip('/') + '/' + uuid
        if is_mtp_url(folder):
            backend, device, relative = _split_location(folder)
            if client.backend != backend:
                # The location was found through, say, KIO, but the session
                # now only offers gvfs: the URL means nothing to this client.
                return False, 'The RC is no longer reachable at this location. Press Detect RC again.'
            parent, _, name = relative.rpartition('/')
            found = name in _list(client, device, parent)
        else:
            found = os.path.isdir(folder)
        if not found:
            return False, f'UUID folder not found on RC:\n{folder}'
        target = folder + '/' + uuid + '.kmz'
        error = _mtp_upload(client, kmz_path, target, overwrite=True)
        if error:
            return False, error
        size = _mtp_size(client, target)
        expected = os.path.getsize(kmz_path)
        if size is not None and size != expected:
            return False, ('The mission on the RC does not match the one sent '
                           f'({size} bytes instead of {expected}). Try again.')
        return True, uuid


def _mtp_send_to_pilot2_download(files, *, timeout=90):
    """MTP counterpart of send_to_pilot2_download: same arguments, same codes.

    Copies each (file name, local path) of `files` into the Download folder of
    the first storage of a DJI Pilot 2 controller, where Pilot 2 imports
    missions from. As in the PowerShell version:
      * the controller is the first device named like "RC Plus" or "RC Pro
        Enterprise" (the gvfs device id, "DJI_RC_Plus_2..." with underscores,
        is also tried, for when the display name cannot be read);
      * nothing is copied when any name, with or without ".kmz", is already
        in Download, because Pilot 2 would import the wrong one;
      * the codes are PILOT2_OK, PILOT2_NO_DEVICE, PILOT2_NO_DOWNLOAD,
        PILOT2_NAME_TAKEN (stdout then holds the name), or 33 when a copy
        fails (stderr then holds the reason).
    `timeout` is accepted for the same signature; each copy has its own
    limit (_MTP_COPY_TIMEOUT on Linux)."""
    del timeout
    with _MtpSession() as client:
        if client is None:
            return PILOT2_NO_DEVICE, '', ''
        try:
            devices = client.list_devices()
        except (OSError, subprocess.SubprocessError):
            devices = []
        device = next((dev for dev in devices
                       if _PILOT2_DEVICE_RE.search(_device_name(client, dev))
                       or _PILOT2_DEVICE_RE.search(dev.replace('_', ' '))), None)
        if device is None:
            return PILOT2_NO_DEVICE, '', ''
        storages = _list(client, device, '')
        if not storages:
            return PILOT2_NO_DOWNLOAD, '', ''
        storage = storages[0]
        download = next((name for name in _list(client, device, storage)
                         if name.lower() == 'download'), None)
        if download is None:
            return PILOT2_NO_DOWNLOAD, '', ''
        relative = storage + '/' + download
        existing = {name.lower() for name in _list(client, device, relative)}
        for name, _path in files:
            if name.lower() in existing or name[:-4].lower() in existing:
                return PILOT2_NAME_TAKEN, name + '\n', ''
        for name, path in files:
            error = _mtp_upload(client, path, _mtp_location(client, device, relative + '/' + name),
                                overwrite=False)
            if error:
                return 33, '', error
        return PILOT2_OK, 'OK\n', ''
