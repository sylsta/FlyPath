"""Checks for the Linux MTP controller access (KIO and gvfs) in controller_storage.

A fake MTP client stands in for extra_packages/mtp_access_kio_gvfs, and the
kioclient / gio commands are captured instead of run."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from FlyPath import controller_storage as cs

OLD = '11111111-1111-1111-1111-111111111111'
NEW = '22222222-2222-2222-2222-222222222222'
HIDDEN = '33333333-3333-3333-3333-333333333333'
STORAGE = 'Internal shared storage'
WAYPOINT = STORAGE + '/Android/data/dji.go.v5/files/waypoint'


def _kmz_bytes(create_ms, coordinates):
    path = tempfile.mktemp(suffix='.kmz')
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('wpmz/template.kml', '<wpml:createTime>%d</wpml:createTime>' % create_ms)
        archive.writestr('wpmz/waylines.wpml', ''.join(
            '<wpml:index>%d</wpml:index><coordinates>%s,%s</coordinates>' % (i, x, y)
            for i, (x, y) in enumerate(coordinates)))
    data = Path(path).read_bytes()
    os.remove(path)
    return data


class FakeClient:
    """In-memory MTP device tree: {device: {relative path: bytes or None (folder)}}."""

    def __init__(self, backend, tree, names=None):
        self.backend = backend
        self.tree = tree
        self.names = names or {}

    def list_devices(self):
        return list(self.tree)

    def get_display_name(self, device):
        return self.names.get(device, device)

    def list_folder(self, device, path):
        path = path.strip('/')
        prefix = path + '/' if path else ''
        names = []
        for entry in self.tree.get(device, {}):
            if entry.startswith(prefix):
                name = entry[len(prefix):].split('/')[0]
                if name and name not in names:
                    names.append(name)
        return names

    def stat(self, device, path):
        files = self.tree.get(device, {})
        path = path.strip('/')
        if path in files and files[path] is not None:
            return False, len(files[path]), None
        if any(entry.startswith(path + '/') for entry in files) or path in files:
            return True, None, None
        return None

    def copy_from_device_to_exact(self, device, src, dst):
        Path(dst).write_bytes(self.tree[device][src.strip('/')])

    def copy_to_device(self, src, device, dst, overwrite=False):
        # Only the WPD client writes itself; the Linux backends use commands.
        assert self.backend == 'wpd'
        if not overwrite and dst in self.tree[device]:
            raise FileExistsError(dst)
        self.tree[device][dst] = Path(src).read_bytes()

    def close(self):
        self.closed = True


def _rc_tree():
    tree = {
        WAYPOINT + '/map_preview/' + OLD: None,
        WAYPOINT + '/map_preview/' + NEW: None,
        WAYPOINT + '/%s/%s.kmz' % (OLD, OLD): _kmz_bytes(1_700_000_000_000, [(1, 2)]),
        WAYPOINT + '/%s/%s.kmz' % (NEW, NEW): _kmz_bytes(1_800_000_000_000, [(3, 4), (5, 6)]),
        WAYPOINT + '/%s/%s.kmz' % (HIDDEN, HIDDEN): _kmz_bytes(1_900_000_000_000, [(7, 8)]),
        STORAGE + '/Download/old.kmz': b'x',
    }
    return tree


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(cs.sys, 'platform', 'linux')


def _use(monkeypatch, client):
    monkeypatch.setattr(cs, '_mtp_client', lambda: client)


def test_locations_round_trip():
    """MTP URLs split into the (backend, device, path) the clients expect,
    and gvfs FUSE folders are recognised as MTP even though they are paths."""
    assert cs._split_location('mtp:/DJI RC 2/' + WAYPOINT) == ('kio', 'DJI RC 2', WAYPOINT)
    assert cs._split_location('mtp://[usb:003,022]/' + WAYPOINT) == (
        'gvfs', 'mtp://[usb:003,022]/', WAYPOINT)
    assert cs._mtp_join(['mtp:/DJI RC 2', STORAGE, 'Android']) == 'mtp:/DJI RC 2/' + STORAGE + '/Android'
    assert cs._mtp_join(['mtp://host/', STORAGE]) == 'mtp://host/' + STORAGE
    assert cs._mtp_join(['mtp://host/']) == 'mtp://host/'
    assert cs.is_mtp_path('/run/user/1000/gvfs/mtp:host=DJI_RC/' + WAYPOINT)
    assert cs.is_mtp_path('/run/user/1000/gvfsd/mtp:host=DJI_RC')
    assert cs.is_mtp_path('mtp:/DJI RC 2/x')
    assert not cs.is_mtp_path('/home/me/waypoint')
    assert not cs.is_mtp_path(None)
    with pytest.raises(ValueError):
        cs._split_location('/home/me/waypoint')


@pytest.mark.parametrize('backend, device, location', [
    ('kio', 'DJI RC 2', 'mtp:/DJI RC 2/' + WAYPOINT),
    ('gvfs', 'mtp://DJI_RC_2_123/', 'mtp://DJI_RC_2_123/' + WAYPOINT),
])
def test_detect_rc_lists_tracked_missions_newest_first(linux, monkeypatch, backend, device, location):
    """Detect RC finds the waypoint folder on the RC (not on the phone also
    plugged in), and lists only the missions DJI Fly shows (map_preview),
    newest first, with their waypoints read from each KMZ."""
    _use(monkeypatch, FakeClient(backend, {'Phone': {'DCIM/a.jpg': b''}, device: _rc_tree()}))

    status, path, missions, detail = cs.list_rc_missions()

    assert (status, path, detail) == ('ok', location, '')
    assert [m['uuid'] for m in missions] == [NEW, OLD]
    assert missions[0]['n_wp'] == 2 and missions[0]['waypoints'] == [(3.0, 4.0), (5.0, 6.0)]


def test_detect_rc_without_missions_or_device(linux, monkeypatch):
    """The statuses the dialog turns into messages: an empty waypoint folder,
    an RC without DJI Fly missions, a device that is not an RC, no MTP."""
    rc = FakeClient('kio', {'DJI RC 2': {STORAGE + '/Android/data/dji.go.v5/files/waypoint/map_preview/x': None}})
    _use(monkeypatch, rc)
    assert cs.list_rc_missions()[:2] == ('no_mission', 'mtp:/DJI RC 2/' + WAYPOINT)

    _use(monkeypatch, FakeClient('kio', {'DJI RC 2': {STORAGE + '/DCIM/a.jpg': b''}}))
    assert cs.list_rc_missions()[0] == 'no_mission'      # an RC without DJI Fly missions

    _use(monkeypatch, FakeClient('kio', {'Pixel 9': {STORAGE + '/DCIM/a.jpg': b''}}))
    assert cs.list_rc_missions()[0] == 'not_connected'

    _use(monkeypatch, None)
    assert cs.list_rc_missions()[0] == 'not_connected'


def test_gvfs_fuse_mount_is_read_as_a_folder(linux, monkeypatch):
    """A gvfs device seen through its FUSE mount is read with file calls, and
    its waypoint folder is still flagged as MTP for writing."""
    root = tempfile.mkdtemp()
    try:
        device = os.path.join(root, 'gvfs', 'mtp:host=DJI_RC_2')
        for relative, data in _rc_tree().items():
            target = os.path.join(device, relative)
            if data is None:
                os.makedirs(target, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                Path(target).write_bytes(data)

        class Fuse(FakeClient):
            def list_folder(self, dev, path):
                return os.listdir(os.path.join(dev, path)) if os.path.isdir(os.path.join(dev, path)) else []

        _use(monkeypatch, Fuse('gvfs', {device: {}}))
        status, path, missions, _ = cs.list_rc_missions()
        assert status == 'ok' and path == os.path.join(device, WAYPOINT)
        assert [m['uuid'] for m in missions] == [NEW, OLD]
        assert cs.is_mtp_path(path)        # written over MTP, not through the mount
    finally:
        shutil.rmtree(root)


def test_locate_browses_mtp_folders(linux, monkeypatch):
    """Locate… shows the RC as a root, lists only folders below it, and reads
    the missions of the folder the pilot picks."""
    _use(monkeypatch, FakeClient('kio', {'DJI RC 2': _rc_tree()}, {'DJI RC 2': 'DJI RC 2'}))

    roots = cs.list_shell_children([])
    assert 'mtp:/DJI RC 2\0DJI RC 2 (USB)' in roots
    assert cs.list_shell_children(['mtp:/DJI RC 2']) == [STORAGE]
    assert cs.list_shell_children(['mtp:/DJI RC 2', STORAGE]) == ['Android', 'Download']
    # files are not offered as folders
    assert cs.list_shell_children(['mtp:/DJI RC 2', STORAGE, 'Download']) == []

    parts = ['mtp:/DJI RC 2'] + WAYPOINT.split('/')
    status, missions = cs.list_missions_at_path(parts)
    assert status == 'ok' and [m['uuid'] for m in missions] == [NEW, OLD]


class Runner:
    """Captures the copy command and applies it to the fake device."""

    def __init__(self, client, returncode=0):
        self.client, self.returncode, self.commands = client, returncode, []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        assert kwargs.get('timeout')
        if self.returncode == 0:
            backend, device, relative = cs._split_location(command[-1])
            self.client.tree[device][relative] = Path(command[-2]).read_bytes()
        return subprocess.CompletedProcess(command, self.returncode, '', 'boom')


def _kmz_file(data=b'new mission'):
    path = tempfile.mktemp(suffix='.kmz')
    Path(path).write_bytes(data)
    return path


@pytest.mark.parametrize('backend, device, tool, flags', [
    ('kio', 'DJI RC 2', 'kioclient', ['--noninteractive', '--overwrite', 'copy']),
    ('gvfs', 'mtp://DJI_RC_2/', 'gio', ['copy']),
])
def test_replace_mission_over_mtp(linux, monkeypatch, backend, device, tool, flags):
    """Send to DJI RC runs the right tool with the right flags, writes into the
    existing mission folder only, and reports a failed copy."""
    client = FakeClient(backend, {device: _rc_tree()})
    _use(monkeypatch, client)
    runner = Runner(client)
    monkeypatch.setattr(cs.subprocess, 'run', runner)
    monkeypatch.setattr(cs.shutil, 'which', lambda name: '/usr/bin/' + name)
    monkeypatch.setattr(cs, '_mtp_module', lambda: type('M', (), {'kio_client': staticmethod(lambda: 'kioclient')}))
    location = cs._mtp_location(client, device, WAYPOINT)
    kmz = _kmz_file()
    try:
        assert cs.copy_kmz_to_mtp(location, OLD, kmz) == (True, OLD)
        target = location + '/%s/%s.kmz' % (OLD, OLD)
        assert runner.commands == [['/usr/bin/' + tool] + flags + [kmz, target]]
        assert client.tree[device][WAYPOINT + '/%s/%s.kmz' % (OLD, OLD)] == b'new mission'

        # A mission folder that is not on the RC is never created.
        missing = '44444444-4444-4444-4444-444444444444'
        ok, detail = cs.copy_kmz_to_mtp(location, missing, kmz)
        assert not ok and 'UUID folder not found' in detail
        assert len(runner.commands) == 1

        runner.returncode = 1
        ok, detail = cs.copy_kmz_to_mtp(location, NEW, kmz)
        assert not ok and 'boom' in detail
    finally:
        os.remove(kmz)


def test_send_to_pilot2_download(linux, monkeypatch):
    """Pilot 2: copies into Download of the RC Plus, never over a mission of
    the same name, and reports a missing controller."""
    device = 'mtp://DJI_RC_Plus_2/'
    client = FakeClient('gvfs', {'Phone': {'DCIM/a.jpg': b''}, device: _rc_tree()},
                        {device: 'DJI RC Plus 2'})
    _use(monkeypatch, client)
    runner = Runner(client)
    monkeypatch.setattr(cs.subprocess, 'run', runner)
    monkeypatch.setattr(cs.shutil, 'which', lambda name: '/usr/bin/' + name)
    kmz = _kmz_file()
    try:
        code, out, _ = cs.send_to_pilot2_download([('old.kmz', kmz)], '')
        assert code == cs.PILOT2_NAME_TAKEN and out.strip() == 'old.kmz'
        assert not runner.commands

        code, out, _ = cs.send_to_pilot2_download([('Survey.kmz', kmz)], '')
        assert code == cs.PILOT2_OK
        assert client.tree[device][STORAGE + '/Download/Survey.kmz'] == b'new mission'
    finally:
        os.remove(kmz)

    _use(monkeypatch, FakeClient('gvfs', {'Phone': {}}))
    assert cs.send_to_pilot2_download([('a.kmz', 'a')], '')[0] == cs.PILOT2_NO_DEVICE


def test_library_picks_kioclient_for_plasma_6(linux, monkeypatch):
    """With kiod6 running (KDE Plasma 6), the library must drive the KF6
    client `kioclient`, not Plasma 5's `kioclient5`, which cannot talk to it."""
    module = cs._mtp_module()
    assert module is not None
    monkeypatch.setattr(module, '_KIOCLIENT', module._KIOCLIENT)   # restored afterwards

    def run(command, **_kwargs):
        running = command[-1] == 'kiod6'
        return subprocess.CompletedProcess(command, 0, '123 kiod6\n' if running else '', '')

    monkeypatch.setattr(module.subprocess, 'run', run)
    monkeypatch.setattr(module.shutil, 'which', lambda name: '/usr/bin/kioclient' if name == 'kioclient' else None)
    assert module.detect_backend() == 'kio'
    assert module.kio_client() == 'kioclient'


def test_mtp_module_per_system(monkeypatch, tmp_path):
    """Linux gets the KIO/gvfs library, Windows the WPD one unless WPD is
    switched off (FLYPATH_MTP=powershell) or the last WPD session crashed;
    FLYPATH_MTP=wpd overrides the crash marker; other systems get none."""
    marker = tmp_path / 'marker'
    monkeypatch.setattr(cs, '_WPD_SESSION_MARKER', str(marker))
    monkeypatch.delenv('FLYPATH_MTP', raising=False)
    monkeypatch.setattr(cs.sys, 'platform', 'linux')
    assert cs._mtp_module().__name__.endswith('mtp_access_kio_gvfs')
    monkeypatch.setattr(cs.sys, 'platform', 'win32')
    assert cs._mtp_module().__name__.endswith('mtp_access_windows')
    marker.write_text('crashed')
    assert cs._mtp_module() is None and 'did not end' in cs._wpd_disabled()
    monkeypatch.setenv('FLYPATH_MTP', 'wpd')
    assert cs._mtp_module() is not None
    marker.unlink()
    monkeypatch.setenv('FLYPATH_MTP', 'powershell')
    assert cs._mtp_module() is None
    monkeypatch.setattr(cs.sys, 'platform', 'darwin')
    assert cs._mtp_module() is None and cs._mtp_client() is None


@pytest.fixture
def windows(monkeypatch, tmp_path):
    """Pretend to be Windows, with the crash marker in a test folder."""
    monkeypatch.setattr(cs.sys, 'platform', 'win32')
    monkeypatch.setattr(cs, '_WPD_SESSION_MARKER', str(tmp_path / 'marker'))
    monkeypatch.delenv('FLYPATH_MTP', raising=False)
    return tmp_path / 'marker'


def test_windows_detect_rc_uses_wpd_and_ends_the_session(windows, monkeypatch):
    """Detect RC on Windows answers from WPD with a wpd:/ location, closes the
    client, removes the session marker, and never starts PowerShell."""
    client = FakeClient('wpd', {'DJI RC 2': _rc_tree()})
    seen = []

    def make_client():
        seen.append(windows.exists())      # the marker exists during the session
        return client

    monkeypatch.setattr(cs, '_mtp_client', make_client)
    monkeypatch.setattr(cs, '_run', lambda *a, **k: pytest.fail('PowerShell must not run'))
    status, location, missions, _ = cs.list_rc_missions()
    assert (status, location) == ('ok', 'wpd:/DJI RC 2/' + WAYPOINT)
    assert [m['uuid'] for m in missions] == [NEW, OLD]
    assert seen == [True] and client.closed and not windows.exists()
    assert cs.shell_path_for_location(location) == 'DJI RC 2\\' + WAYPOINT.replace('/', '\\')
    assert cs.shell_path_for_location('mtp:/DJI RC 2/x') is None


def test_windows_detect_rc_falls_back_to_powershell(windows, monkeypatch):
    """No WPD device (or WPD off): the original PowerShell scan runs."""
    _use(monkeypatch, None)

    class Ran(Exception):
        pass

    def run(*_args, **_kwargs):
        raise Ran()

    monkeypatch.setattr(cs, '_run', run)
    status, _path, _missions, detail = cs.list_rc_missions()
    assert status == 'error' and 'PowerShell' in detail     # the PowerShell branch ran
    assert not windows.exists()


def test_session_marker_survives_only_a_crash(windows, monkeypatch):
    """A Python error inside a session still removes the marker; only a
    process crash (simulated: marker left) disables WPD next time."""

    def broken():
        raise ValueError('boom')

    monkeypatch.setattr(cs, '_mtp_client', lambda: FakeClient('wpd', {}))
    with pytest.raises(ValueError):
        with cs._MtpSession():
            broken()
    assert not windows.exists() and cs._wpd_disabled() is None
    windows.write_text('left by a crash')
    assert cs._wpd_disabled() is not None
    assert cs._MtpSession().guarded is False      # no WPD session at all now


def test_windows_replace_mission_through_wpd(windows, monkeypatch):
    """Send to DJI RC on Windows: the WPD client writes the KMZ itself
    (overwrite = safe replace), no command is run."""
    client = FakeClient('wpd', {'DJI RC 2': _rc_tree()})
    _use(monkeypatch, client)
    monkeypatch.setattr(cs.subprocess, 'run', lambda *a, **k: pytest.fail('no command on Windows'))
    kmz = _kmz_file()
    try:
        location = 'wpd:/DJI RC 2/' + WAYPOINT
        assert cs.copy_kmz_to_mtp(location, OLD, kmz) == (True, OLD)
        assert client.tree['DJI RC 2'][WAYPOINT + '/%s/%s.kmz' % (OLD, OLD)] == b'new mission'
        ok, detail = cs.copy_kmz_to_mtp(location, '44444444-4444-4444-4444-444444444444', kmz)
        assert not ok and 'UUID folder not found' in detail
    finally:
        os.remove(kmz)
    assert not windows.exists()


def test_windows_pilot2_uses_wpd_then_powershell(windows, monkeypatch):
    """Pilot 2 on Windows: WPD copies when it finds the RC Plus; with no
    controller seen by WPD, the PowerShell copy runs instead."""
    device = 'DJI RC Plus 2'
    client = FakeClient('wpd', {device: _rc_tree()})
    _use(monkeypatch, client)
    kmz = _kmz_file()
    try:
        assert cs.send_to_pilot2_download([('Survey.kmz', kmz)], '')[0] == cs.PILOT2_OK
        assert client.tree[device][STORAGE + '/Download/Survey.kmz'] == b'new mission'

        _use(monkeypatch, FakeClient('wpd', {'Pixel 9': {}}))
        # _run returns (result, its temporary folder), which the caller deletes.
        monkeypatch.setattr(cs, '_run', lambda *a, **k: (subprocess.CompletedProcess([], 0, 'OK', ''),
                                                         tempfile.mkdtemp()))
        assert cs.send_to_pilot2_download([('Other.kmz', kmz)], '') == (0, 'OK', '')
    finally:
        os.remove(kmz)
