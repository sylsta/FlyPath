"""Check extra_packages/mtp_access_windows against a real DJI RC, outside QGIS.

Why outside QGIS: the module calls Windows COM methods by their position in
the vtable. If a position or a signature were wrong, Python would not raise
an error, the process would crash. Run here, a crash only stops this script,
and the last "..." line printed shows which call it was.

Usage, from the OSGeo4W Shell (Start menu > QGIS > OSGeo4W Shell), in the
FlyPath folder, with the RC connected by USB, unlocked, file transfer allowed:

    python tools\\check_mtp_windows.py            read only: lists, reads
    python tools\\check_mtp_windows.py --write    also writes, see below
    python tools\\check_mtp_windows.py --write --mission <uuid>

Read only (default), nothing on the RC is changed:
  1. lists the WPD devices and their storages;
  2. finds the DJI Fly waypoint folder and lists the missions;
  3. downloads each mission's KMZ and checks it is a readable KMZ.

With --write, two harmless writes:
  4. creates a small text file in the RC's Download folder, reads it back,
     then deletes it (upload, download, delete);
  5. downloads the KMZ of one mission (the newest, or --mission), replaces
     it on the RC with *exactly the same bytes* (the safe replace: temporary
     copy, delete, rename), and checks the RC then holds the same bytes.
     The mission is unchanged; open it in DJI Fly afterwards to confirm.

Send the whole output back: it holds no personal data beyond device and
folder names.
"""

import argparse
import hashlib
import importlib.util
import platform
import struct
import sys
import tempfile
import time
import traceback
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "extra_packages" / "mtp_access_windows" / "mtp_access_windows.py"
WAYPOINT_PARTS = ["Android", "data", "dji.go.v5", "files", "waypoint"]

failures = []


def step(text):
    """Announce a call before making it, flushed: the last line printed before
    a crash names the call that crashed."""
    print(f"... {text}", flush=True)


def ok(text):
    print(f"OK  {text}", flush=True)


def fail(text):
    failures.append(text)
    print(f"FAIL {text}", flush=True)
    traceback.print_exc()
    sys.stdout.flush()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


def load_module():
    spec = importlib.util.spec_from_file_location("mtp_access_windows", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def find_waypoint(client, device):
    """Path of the DJI Fly waypoint folder on the device, or None."""
    for storage in [""] + client.list_folder(device, ""):
        base = "/".join(([storage] if storage else []) + WAYPOINT_PARTS[:-1])
        if WAYPOINT_PARTS[-1] in client.list_folder(device, base):
            return base + "/" + WAYPOINT_PARTS[-1]
    return None


def kmz_create_time(path):
    """The mission's createTime from its KMZ, 0 when unreadable."""
    try:
        with zipfile.ZipFile(path) as archive:
            text = archive.read("wpmz/template.kml").decode("utf-8", "replace")
        start = text.find("<wpml:createTime>")
        if start < 0:
            return 0
        return int(text[start + 17:text.find("</wpml:createTime>")])
    except Exception:
        return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--write", action="store_true", help="also run the two harmless write checks")
    parser.add_argument("--mission", help="UUID of the mission to re-send with --write (default: newest)")
    args = parser.parse_args()

    print(f"Python {sys.version.split()[0]} {struct.calcsize('P') * 8}-bit, {platform.platform()}")
    if sys.platform != "win32":
        print("This check needs Windows.")
        return 2

    step("loading the module")
    wpd = load_module()
    ok(f"module loaded from {MODULE}")

    step("CoInitializeEx + IPortableDeviceManager (CoCreateInstance, GetDevices, GetDeviceFriendlyName)")
    try:
        client = wpd.MTPClient()
    except RuntimeError as exc:
        print(f"No device: {exc}")
        return 1
    try:
        devices = client.list_devices()
        ok(f"devices: {devices}")

        rc = None
        for device in devices:
            step(f"{device}: IPortableDevice Open/Content, EnumObjects/Next, GetValues on the root")
            try:
                storages = client.list_folder(device, "")
                ok(f"{device}: storages {storages}")
            except Exception:
                fail(f"{device}: listing the root")
                continue
            step(f"{device}: looking for the DJI Fly waypoint folder")
            try:
                waypoint = find_waypoint(client, device)
            except Exception:
                fail(f"{device}: looking for the waypoint folder")
                continue
            if waypoint:
                ok(f"{device}: waypoint folder {waypoint}")
                rc = rc or (device, waypoint)
            else:
                print(f"    {device}: no DJI Fly waypoint folder")

        if rc is None:
            print("No DJI Fly waypoint folder on any device: stopping here.")
            return 1 if failures else 0
        device, waypoint = rc

        step("listing the missions (folder names, stat)")
        names = client.list_folder(device, waypoint)
        uuids = [n for n in names if len(n) == 36 and n.count("-") == 4]
        ok(f"{len(uuids)} mission folder(s); other entries: {[n for n in names if n not in uuids]}")

        temp = Path(tempfile.mkdtemp(prefix="flypath_check_"))
        newest = None
        for uuid in uuids:
            kmz = f"{waypoint}/{uuid}/{uuid}.kmz"
            step(f"stat + download {uuid}.kmz (Transfer, GetStream, Read)")
            try:
                info = client.stat(device, kmz)
                local = temp / f"{uuid}.kmz"
                client.copy_from_device_to_exact(device, kmz, str(local))
                created = kmz_create_time(local)
                same = info and info[1] == local.stat().st_size
                ok(f"{uuid}.kmz: {local.stat().st_size} bytes (stat says {info and info[1]}), "
                   f"createTime {created}, sha {digest(local)}{'' if same else '  <- SIZE MISMATCH'}")
                if not same:
                    failures.append(f"{uuid}: size mismatch")
                if newest is None or created > newest[1]:
                    newest = (uuid, created)
            except Exception:
                fail(f"downloading {uuid}.kmz")

        if not args.write:
            print("\nRead-only checks done. Run again with --write for the write checks.")
            return 1 if failures else 0

        # 4. Upload, download, delete in Download.
        storage = waypoint.split("/")[0] if not waypoint.startswith("Android/") else ""
        download_folder = "/".join(p for p in (storage, "Download") if p)
        name = f"flypath-check-{int(time.time())}.txt"
        source = temp / name
        source.write_bytes(b"FlyPath MTP check, safe to delete.\n" * 50)
        step(f"upload {download_folder}/{name} (CreateObjectWithPropertiesAndData, Write, Commit)")
        try:
            client.copy_to_device(str(source), device, f"{download_folder}/{name}")
            back = temp / ("back-" + name)
            client.copy_from_device_to_exact(device, f"{download_folder}/{name}", str(back))
            if back.read_bytes() != source.read_bytes():
                raise AssertionError("the file read back differs")
            ok("upload + read back")
            step(f"delete {download_folder}/{name} (PropVariantCollection Add, Delete)")
            client.delete(device, f"{download_folder}/{name}")
            if name in client.list_folder(device, download_folder):
                raise AssertionError("still listed after delete")
            ok("delete")
        except Exception:
            fail("upload / delete in Download")

        # 5. Safe replace of one mission with the same bytes.
        uuid = args.mission or (newest and newest[0])
        if not uuid:
            print("No mission to re-send.")
            return 1 if failures else 0
        kmz = f"{waypoint}/{uuid}/{uuid}.kmz"
        original = temp / f"{uuid}.kmz"
        step(f"re-send {uuid}.kmz with the same bytes (temporary copy, delete, SetValues rename)")
        try:
            if not original.exists():
                client.copy_from_device_to_exact(device, kmz, str(original))
            client.copy_to_device(str(original), device, kmz, overwrite=True)
            entries = client.list_folder(device, f"{waypoint}/{uuid}")
            after = temp / f"after-{uuid}.kmz"
            client.copy_from_device_to_exact(device, kmz, str(after))
            if digest(after) != digest(original):
                raise AssertionError("the RC holds different bytes after the replace")
            leftovers = [e for e in entries if e.endswith(wpd.TEMP_SUFFIX)]
            if leftovers:
                raise AssertionError(f"temporary copy left: {leftovers}")
            ok(f"safe replace of {uuid}.kmz; folder now holds {entries}")
            print("    Now open DJI Fly on the RC and check this mission still opens.")
        except Exception:
            fail(f"safe replace of {uuid}.kmz")
        return 1 if failures else 0
    finally:
        step("closing the device connections (Close, Release)")
        client.close()
        ok("closed")
        print(f"\n{len(failures)} failure(s)" + (f": {failures}" if failures else ""))


if __name__ == "__main__":
    sys.exit(main())
