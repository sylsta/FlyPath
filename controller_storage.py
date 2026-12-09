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
    if sys.platform.startswith('linux'):
        return _linux_send_to_pilot2_download(files, timeout=timeout)
    if sys.platform != 'win32':
        return None, '', 'Copying to the controller over USB needs Windows or Linux.'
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
            if sys.platform.startswith('linux'):
                roots.extend(_linux_mtp_roots(
                    {root.partition('\0')[0] for root in roots}))
            return roots
        if is_mtp_url(parts[0]):
            return _linux_mtp_children(parts)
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
        if is_mtp_url(parts[0]):
            return _linux_missions_at_url(_mtp_join(parts))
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
    if sys.platform.startswith('linux'):
        return _linux_rc_missions()
    if sys.platform != 'win32':
        return 'not_connected', None, [], ''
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


# ── Linux: MTP through KIO (KDE Plasma) or gvfs (GNOME and others) ─────────
#
# An MTP controller is reached with extra_packages/mtp_access_kio_gvfs, which
# drives the desktop's own MTP service: ``kioclient`` on KDE, ``gio`` or the
# gvfs FUSE mount elsewhere. A waypoint folder is then named by a location:
#   mtp:/<device>/<storage>/...        KIO
#   mtp://<host>/<storage>/...         gvfs, reached through gio
#   /run/user/<uid>/gvfs/mtp:host=...  gvfs FUSE mount (a plain folder)
# Files are always written with kioclient or gio, never through the FUSE
# mount: MTP cannot rewrite a file in place, while both tools replace it.

_GVFS_MTP_RE = re.compile(r'/gvfsd?/mtp[^/]*(/|$)')
_RC_DEVICE_RE = re.compile(r'DJI|\bRC\b')
_PILOT2_DEVICE_RE = re.compile(r'RC PLUS|RC Pro Enterprise', re.IGNORECASE)
_MTP_COPY_TIMEOUT = 120


def is_mtp_url(location):
    """True for a KIO (mtp:/...) or gio (mtp://...) MTP location."""
    return isinstance(location, str) and location.startswith('mtp:/')


def is_mtp_path(location):
    """True when `location` is on an MTP device: a KIO or gio location, or a
    folder inside a gvfs MTP mount. Such a folder must be written over MTP."""
    if not location:
        return False
    return is_mtp_url(location) or bool(_GVFS_MTP_RE.search(location))


def _mtp_join(parts):
    """Join a browser path whose first part is an MTP location."""
    rest = '/'.join(part.strip('/') for part in parts[1:] if part.strip('/'))
    return parts[0].rstrip('/') + '/' + rest if rest else parts[0]


def _split_mtp_url(location):
    """Split a KIO or gio location into (backend, device, relative path)."""
    if location.startswith('mtp://'):
        host, _, relative = location[len('mtp://'):].partition('/')
        return 'gvfs', 'mtp://' + host + '/', relative.strip('/')
    device, _, relative = location[len('mtp:/'):].lstrip('/').partition('/')
    return 'kio', device, relative.strip('/')


def _mtp_location(client, device, relative):
    """Location of `relative` on `device`, as given by the MTP client."""
    relative = relative.strip('/')
    if client.backend == 'kio':
        return 'mtp:/' + device + ('/' + relative if relative else '')
    if device.startswith('mtp://'):
        return device.rstrip('/') + '/' + relative
    return os.path.join(device, relative) if relative else device


def _linux_mtp_module():
    """The Linux MTP module shipped in extra_packages, or None."""
    try:
        from .extra_packages.mtp_access_kio_gvfs import mtp_access_kio_gvfs as module
    except ImportError:
        try:
            from extra_packages.mtp_access_kio_gvfs import mtp_access_kio_gvfs as module
        except ImportError:
            return None
    return module


def _linux_client():
    """An MTP client for the desktop's MTP service, or None if there is none."""
    module = _linux_mtp_module()
    if module is None:
        return None
    try:
        return module.MTPClient()
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return None


def _device_name(client, device):
    try:
        return client.get_display_name(device) or device
    except (OSError, subprocess.SubprocessError):
        return device


def _list(client, device, relative):
    """Names in a device folder; [] when it is missing or cannot be read."""
    try:
        return client.list_folder(device, relative.strip('/'))
    except (OSError, subprocess.SubprocessError):
        return []


def _is_folder(client, device, relative):
    try:
        info = client._stat(device, relative.strip('/'))
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(info and info[0])


def _linux_rc_missions():
    """Find the DJI Fly waypoint folder on an MTP device and list its missions."""
    client = _linux_client()
    if client is None:
        return 'not_connected', None, [], ''
    parent = '/'.join(_RC_REL_PARTS[:-1])
    leaf = _RC_REL_PARTS[-1]
    device_seen = False
    try:
        devices = client.list_devices()
    except (OSError, subprocess.SubprocessError) as exc:
        return 'error', None, [], f'Could not list the USB devices: {exc}'
    for device in devices:
        if _RC_DEVICE_RE.search(_device_name(client, device)):
            device_seen = True
        # The waypoint folder sits in a storage ("Internal shared storage"),
        # or, on some devices, at the root.
        for storage in [''] + _list(client, device, ''):
            base = (storage + '/' + parent) if storage else parent
            if leaf not in _list(client, device, base):
                continue
            relative = base + '/' + leaf
            location = _mtp_location(client, device, relative)
            status, missions = _linux_missions_at(client, device, relative)
            if status == 'error':
                return 'error', location, [], 'Could not read the missions on the RC.'
            if not missions:
                return 'no_mission', location, [], ''
            return 'ok', location, missions, ''
    return ('no_mission' if device_seen else 'not_connected'), None, [], ''


def _linux_missions_at_url(location):
    """Return (status, missions) for a KIO or gio waypoint folder location."""
    backend, device, relative = _split_mtp_url(location)
    client = _linux_client()
    if client is None or client.backend != backend:
        return 'error', []
    return _linux_missions_at(client, device, relative)


def _linux_missions_at(client, device, relative):
    """Return (status, missions) for a waypoint folder on an MTP device."""
    if client.backend != 'kio' and not device.startswith('mtp://'):
        # A gvfs FUSE mount: read it as a folder.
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
                pass
            metadata = _read_kmz_meta(kmz) if os.path.exists(kmz) else (0, 0, [])
            missions.append(_mission(uuid, *metadata))
        missions.sort(key=lambda item: item['create_ms'] or 0, reverse=True)
        return ('ok' if missions else 'no_mission'), missions
    except Exception:
        return 'error', []
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _linux_mtp_roots(known):
    """Browser roots for the MTP devices the folder roots do not show yet."""
    client = _linux_client()
    if client is None:
        return []
    roots = []
    try:
        devices = client.list_devices()
    except (OSError, subprocess.SubprocessError):
        return []
    for device in devices:
        location = _mtp_location(client, device, '')
        if location not in known:
            roots.append(location + '\0' + _device_name(client, device) + ' (USB)')
    return roots


def _linux_mtp_children(parts):
    """Child folders of a KIO or gio location, for the folder browser."""
    backend, device, relative = _split_mtp_url(_mtp_join(parts))
    client = _linux_client()
    if client is None or client.backend != backend:
        return []
    names = sorted(name for name in _list(client, device, relative)
                   if not name.startswith('.'))
    return [name for name in names
            if _is_folder(client, device, f'{relative}/{name}' if relative else name)]


def _mtp_tool(module, kio):
    """The command that writes to the device: kioclient, or gio for gvfs."""
    name = module.kio_client() if kio else 'gio'
    return shutil.which(name)


def _mtp_upload(local_path, target, *, overwrite):
    """Copy a local file to an MTP location or gvfs mount path.

    Returns None on success, or an error message."""
    module = _linux_mtp_module()
    if module is None:
        return 'The Linux MTP module is missing from the plugin.'
    kio = target.startswith('mtp:/') and not target.startswith('mtp://')
    tool = _mtp_tool(module, kio)
    if not tool:
        return ('Neither kioclient nor gio was found: install KDE\'s kio-extras '
                'or GNOME\'s gvfs-backends for MTP.')
    if kio:
        command = [tool, '--noninteractive'] + (['--overwrite'] if overwrite else [])
        command += ['copy', local_path, target]
    else:
        # gio replaces an existing file unless asked to prompt (-i).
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
    """Size of a file on the device, or None when it cannot be read."""
    try:
        if is_mtp_url(target):
            _backend, device, relative = _split_mtp_url(target)
            info = client._stat(device, relative)
            return info[1] if info else None
        return os.path.getsize(target)
    except (OSError, subprocess.SubprocessError):
        return None


def copy_kmz_to_mtp_linux(waypoint_path, uuid, kmz_path):
    """Replace <waypoint>/<uuid>/<uuid>.kmz on an MTP controller on Linux.

    Returns (True, uuid) on success, or (False, error message)."""
    client = _linux_client()
    if client is None:
        return False, ('No MTP service found. Connect the RC by USB, allow file '
                       'transfer on it, and press Detect RC again.')
    folder = waypoint_path.rstrip('/') + '/' + uuid
    if is_mtp_url(folder):
        backend, device, relative = _split_mtp_url(folder)
        if client.backend != backend:
            return False, 'The RC is no longer reachable at this location. Press Detect RC again.'
        parent, _, name = relative.rpartition('/')
        found = name in _list(client, device, parent)
    else:
        found = os.path.isdir(folder)
    if not found:
        return False, f'UUID folder not found on RC:\n{folder}'
    target = folder + '/' + uuid + '.kmz'
    error = _mtp_upload(kmz_path, target, overwrite=True)
    if error:
        return False, error
    size = _mtp_size(client, target)
    if size is not None and size != os.path.getsize(kmz_path):
        return False, ('The mission on the RC does not match the one sent '
                       f'({size} bytes instead of {os.path.getsize(kmz_path)}). Try again.')
    return True, uuid


def _linux_send_to_pilot2_download(files, *, timeout=90):
    """Linux version of send_to_pilot2_download: same arguments and codes."""
    del timeout     # each copy has its own time limit
    client = _linux_client()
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
        error = _mtp_upload(path, _mtp_location(client, device, relative + '/' + name),
                            overwrite=False)
        if error:
            return 33, '', error
    return PILOT2_OK, 'OK\n', ''
