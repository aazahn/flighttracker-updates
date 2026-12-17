# Self-update for the flight display: fetch a newer version of the program
# from the internet, put it in place, and be able to go back.
#
# How an update goes:
#   1. code.py asks for the release list (version.json at UPDATE_URL): a
#      version number, a folder, each file's size and SHA-256 fingerprint,
#      and a signature over all of that.
#   2. signed() checks the signature against the display's own key. The key
#      is in settings.toml on the display and on the computer that makes the
#      releases, and nowhere else: not in the place the releases are fetched
#      from. So whoever controls that place still cannot make the display
#      accept a file: a changed file has another fingerprint, and a changed
#      list has no valid signature.
#   3. download() fetches every file that differs from the one on the display
#      into /new, checking size and fingerprint as it arrives. Nothing in use
#      has been touched yet, so a failure here changes nothing.
#   4. swap() moves the files in use to /old and the new ones into place.
#   5. The display restarts. The starter (code.txt) counts the starts: the
#      new version has TRIAL_STARTS of them to get as far as confirm(). If it
#      never does (it crashes, hangs, or the power went during the swap), the
#      starter moves the files in /old back and the old version runs again.
#
# The state of all this is eight bytes of the chip's non-volatile memory,
# well away from the saved settings at its start:
#   0-1  "FU", marking the bytes as ours
#   2    1 if the computer may write the files over USB (see boot.py)
#   3    stage: 0 nothing going on, 1 swap begun, 2 new version on trial
#   4    starts the version on trial has left
#   5-6  the version on trial; after going back, the version that failed
#   7    the starter's own version, written by the starter (0: no starter)
# code.txt and boot.py use the same bytes and must agree with this file.
#
# The files this module may replace are the program's own: never the
# starter, boot.py, settings.toml or the libraries.

import binascii
import hashlib
import json
import os

import microcontroller

ROOT = ""  # the Mac-side tests point this at a folder
AT = 2040
MAGIC = b"FU"
USB, STAGE, TRIES, ON_TRIAL, STARTER = 2, 3, 4, 5, 7
NOTHING, SWAPPING, TRIAL = 0, 1, 2
TRIAL_STARTS = 3
CHUNK = 1024
NAME_OK = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-."
NEVER = ("code.txt", "boot.py", "settings.toml", "boot_out.txt")


def state():
    """The eight state bytes as a list (all zero after the mark if unused)."""
    raw = bytes(microcontroller.nvm[AT : AT + 8])
    if raw[0:2] != MAGIC:
        return [MAGIC[0], MAGIC[1], 0, 0, 0, 0, 0, 0]
    return list(raw)


def keep(values):
    microcontroller.nvm[AT : AT + 8] = bytes(values)


def installed():
    """What is on the display: the release list it was installed from, or
    version 0 with no files if it never had one."""
    try:
        with open(ROOT + "/version.json") as f:
            found = json.load(f)
        if isinstance(found["version"], int) and isinstance(found["files"], dict):
            return found
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"version": 0, "files": {}}


def path_ok(path):
    """True if `path` is one a release may bring: a plain name, at most one
    folder deep, and not one of the files that are never replaced."""
    parts = path.split("/") if isinstance(path, str) else []
    if not 1 <= len(parts) <= 2 or path in NEVER or parts[0] in ("lib", "old", "new", "sd"):
        return False
    for part in parts:
        if not part or part[0] == "." or any(ch not in NAME_OK for ch in part):
            return False
    return True


def sound(found):
    """True if `found` (the release list as fetched) is one this program can
    install: every part present, of the right kind, and safe to act on."""
    try:
        if not isinstance(found["version"], int) or not 0 < found["version"] < 65536:
            return False
        if not path_ok(found["folder"]) or "/" in found["folder"]:
            return False
        if not isinstance(found.get("notes", ""), str) or not found["files"]:
            return False
        for path, mark in found["files"].items():
            if not path_ok(path) or len(mark) != 2:
                return False
            if not isinstance(mark[0], int) or not isinstance(mark[1], str) or len(mark[1]) != 64:
                return False
        return isinstance(found.get("needs", 1), int) and isinstance(found.get("sig", ""), str)
    except (KeyError, TypeError, AttributeError):
        return False


def keyed(key, text):
    """HMAC-SHA256 of `text` under `key`, as 64 hexadecimal digits: a
    fingerprint that only someone who has the key can produce."""
    key = key.encode("utf-8")
    if len(key) > 64:
        digest = hashlib.new("sha256")
        digest.update(key)
        key = digest.digest()
    key += bytes(64 - len(key))
    inner = hashlib.new("sha256")
    inner.update(bytes(b ^ 0x36 for b in key))
    inner.update(text.encode("utf-8"))
    outer = hashlib.new("sha256")
    outer.update(bytes(b ^ 0x5C for b in key))
    outer.update(inner.digest())
    return binascii.hexlify(outer.digest()).decode()


def signature(release, key):
    """The signature a release list should carry: everything in it that the
    display acts on or shows, in a fixed order, under the key."""
    lines = [
        str(release["version"]),
        release["folder"],
        str(release.get("needs", 1)),
        release.get("notes", ""),
    ]
    for path in sorted(release["files"]):
        lines.append("{} {} {}".format(path, release["files"][path][0], release["files"][path][1]))
    return keyed(key, "\n".join(lines))


def signed(release, key):
    """True if `release` was made by someone holding `key`. Always False
    without a key: a display that has none accepts no update."""
    if not key or len(key) < 16:
        return False
    return release.get("sig") == signature(release, key)


def flat(path):
    """A file's name in /new and /old, which have no folders of their own."""
    return path.replace("/", "~")


def exists(path):
    try:
        os.stat(ROOT + "/" + path)
        return True
    except OSError:
        return False


def measure(path):
    """[size, fingerprint] of a file on the display, or None if it is not there."""
    size, digest = 0, hashlib.new("sha256")
    try:
        with open(ROOT + "/" + path, "rb") as f:
            while True:
                data = f.read(CHUNK)
                if not data:
                    break
                size += len(data)
                digest.update(data)
    except OSError:
        return None
    return [size, binascii.hexlify(digest.digest()).decode()]


def wanted(release):
    """The files of `release` that differ from what is on the display."""
    return sorted(p for p, mark in release["files"].items() if measure(p) != list(mark))


def ensure(folder):
    try:
        os.mkdir(ROOT + "/" + folder)
    except OSError:  # it is there already
        pass


def empty(folder):
    """Remove every file in a folder; no error if there is no such folder."""
    try:
        names = os.listdir(ROOT + "/" + folder)
    except OSError:
        return
    for name in names:
        os.remove(ROOT + "/" + folder + "/" + name)


def fetch(session, url, path, mark, tick):
    """Download one file into /new, checking it as it arrives. `tick` is
    called often (it feeds the watchdog). Raises an error if the file cannot
    be had or is not exactly the one the release list describes."""
    tick()
    resp = session.get(url, headers={"User-Agent": "FlightTrackerDisplay/1.0"}, timeout=20)
    size, digest = 0, hashlib.new("sha256")
    try:
        if resp.status_code != 200:
            raise RuntimeError("update HTTP {}".format(resp.status_code))
        with open(ROOT + "/new/" + flat(path), "wb") as f:
            for data in resp.iter_content(CHUNK):
                f.write(data)
                size += len(data)
                digest.update(data)
                tick()
    finally:
        resp.close()
    if [size, binascii.hexlify(digest.digest()).decode()] != list(mark):
        raise RuntimeError("update file damaged: " + path)


def download(session, base, release, tick, progress):
    """Fetch what `release` needs into /new. `progress(i, n)` is called before
    file i of n. Returns the paths fetched. Nothing in use is touched."""
    ensure("new")
    empty("new")
    paths = wanted(release)
    for i, path in enumerate(paths):
        progress(i + 1, len(paths))
        url = "{}/{}/{}".format(base, release["folder"], path)
        fetch(session, url, path, release["files"][path], tick)
    with open(ROOT + "/new/version.json", "w") as f:
        json.dump(release, f)
    return paths


def swap(release, paths):
    """Put the downloaded files in place, keeping the ones they replace in
    /old with a list of what was done. While this runs the state says "swap
    begun", so if the power goes the starter puts everything back; afterwards
    it says "on trial"."""
    ensure("old")
    empty("old")
    paths = list(paths) + ["version.json"]
    with open(ROOT + "/old/files.txt", "w") as f:
        # "=" a file that had an older version, "+" one that is new
        f.write("\n".join(("=" if exists(p) else "+") + p for p in paths))
    values = state()
    values[STAGE], values[TRIES] = SWAPPING, TRIAL_STARTS
    values[ON_TRIAL], values[ON_TRIAL + 1] = release["version"] >> 8, release["version"] & 0xFF
    keep(values)
    for path in paths:
        folder = path.rpartition("/")[0]
        if folder:
            ensure(folder)
        if exists(path):
            os.rename(ROOT + "/" + path, ROOT + "/old/" + flat(path))
        os.rename(ROOT + "/new/" + flat(path), ROOT + "/" + path)
    if hasattr(os, "sync"):
        os.sync()
    values[STAGE] = TRIAL
    keep(values)


def on_trial():
    """True while a freshly installed version has not yet proved itself."""
    return state()[STAGE] == TRIAL


def confirm():
    """The version on trial works: stop counting its starts and throw the old
    files away. Returns True if there was one on trial."""
    values = state()
    if values[STAGE] != TRIAL:
        return False
    values[STAGE] = values[TRIES] = values[ON_TRIAL] = values[ON_TRIAL + 1] = 0
    keep(values)
    try:
        empty("old")
        empty("new")
    except OSError:
        pass
    return True


def gave_up():
    """The version the starter took off again because it did not start
    properly, or 0. Cleared by forget() or by a later update that works."""
    values = state()
    if values[STAGE] != NOTHING:
        return 0
    return (values[ON_TRIAL] << 8) | values[ON_TRIAL + 1]


def forget():
    """Forget which version failed, so that it can be tried again."""
    values = state()
    if values[STAGE] == NOTHING and (values[ON_TRIAL] or values[ON_TRIAL + 1]):
        values[ON_TRIAL] = values[ON_TRIAL + 1] = 0
        keep(values)


def starter():
    """The version of the starter (code.txt) that started this run, or 0 if
    the program was started without one: then nothing could put a bad update
    back, and updates are refused."""
    return state()[STARTER]
