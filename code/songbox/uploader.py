#!/usr/bin/env python3
"""
Copy finished SongBox clips to another folder, such as a network drive.

Recordings are always saved on the Pi first, so nothing is lost if the network
drive is unavailable; anything not yet copied is picked up on the next pass.
Clips are filed into one subfolder per day, e.g. <dest>/2026-12-21/.

Usually this runs inside the recorders (their --upload-to and --animal
options), but it can also be run on its own, e.g. to copy older recordings:
    uv run uploader.py --to /mnt/drive/Subjects --animal NAME           # copy once
    uv run uploader.py --to /mnt/drive/Subjects --animal NAME --watch   # keep copying
"""

import argparse
import os
import re
import shutil
import threading
import time

CLIP_EXTENSIONS = (".wav", ".mp4")
DATE_IN_NAME = re.compile(r"_(\d{4})(\d{2})(\d{2})_\d{6}")


def finished_clips(src):
    """Clip files in `src` that are completely written. The recorders write to
    hidden or .part files and only rename them to their final name when done."""
    for name in sorted(os.listdir(src)):
        if (name.startswith(".") or ".part" in name
                or not name.lower().endswith(CLIP_EXTENSIONS)):
            continue
        path = os.path.join(src, name)
        if os.path.isfile(path):
            yield name, path


def destination_for(name, dest):
    m = DATE_IN_NAME.search(name)
    day = f"{m[1]}-{m[2]}-{m[3]}" if m else "undated"
    return os.path.join(dest, day, name)


def is_available(src, dest):
    """True if `dest` (or, if it doesn't exist yet, its nearest existing parent
    folder) is on a different drive from `src`. If the network drive isn't
    connected, its mount folder is just an empty folder on the Pi's own card,
    and copying there would only waste space."""
    dest = os.path.abspath(dest)
    while not os.path.exists(dest) and os.path.dirname(dest) != dest:
        dest = os.path.dirname(dest)
    try:
        return os.stat(dest).st_dev != os.stat(src).st_dev
    except OSError:
        return False


def upload_pending(src, dest, delete=False):
    """Copy every finished clip in `src` that isn't already in `dest`.
    With delete=True, remove each local file once its copy is verified.
    Returns the number of files copied. Raises OSError if the drive fails."""
    if not is_available(src, dest):
        raise OSError(f"{dest} isn't available (is the network drive connected?)")
    copied = 0
    for name, path in finished_clips(src):
        target = destination_for(name, dest)
        size = os.path.getsize(path)
        if not (os.path.exists(target) and os.path.getsize(target) == size):
            os.makedirs(os.path.dirname(target), exist_ok=True)
            tmp = target + ".part"
            shutil.copyfile(path, tmp)
            if os.path.getsize(tmp) != size:
                os.remove(tmp)
                raise OSError(f"copy of {name} came out the wrong size")
            os.replace(tmp, target)
            copied += 1
        if delete:
            os.remove(path)
    return copied


def start_uploader(src, dest, interval=30.0, delete=False):
    """Run upload_pending every `interval` seconds in a background thread.
    Returns a function that stops the thread after one last pass."""
    stop = threading.Event()

    def loop():
        warned = False
        while True:
            try:
                n = upload_pending(src, dest, delete)
                if n:
                    print(f"  uploaded {n} file(s) to {dest}", flush=True)
                if warned:
                    print(f"  upload drive is back: {dest}", flush=True)
                warned = False
            except OSError as e:
                if not warned:  # say it once, not every pass
                    print(f"  WARNING: upload paused, clips are kept on the Pi ({e})",
                          flush=True)
                warned = True
            if stop.is_set():
                return
            stop.wait(interval)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()

    def stop_and_flush(timeout=60.0):
        stop.set()
        thread.join(timeout)

    return stop_and_flush


def main():
    from threshold_recorder import DEFAULT_ANIMAL, DEFAULT_OUTDIR

    p = argparse.ArgumentParser(description="Copy finished clips to another folder.")
    p.add_argument("--to", default=os.environ.get("SONGBOX_UPLOAD_TO"),
                   help="Folder to copy clips into. With --animal, the folder with one "
                        "subfolder per animal. Default: $SONGBOX_UPLOAD_TO, if set")
    p.add_argument("--animal", default=DEFAULT_ANIMAL,
                   help="Copy this animal's clips (from SongBox/data/recordings/<animal>/) "
                        f"into <to>/<animal>/songbox/. Default: {DEFAULT_ANIMAL}")
    p.add_argument("--from", dest="src",
                   help="Folder with the recordings. "
                        "Default: SongBox/data/recordings[/<animal>]")
    p.add_argument("--delete", action="store_true",
                   help="Delete each clip from the Pi once it has been copied.")
    p.add_argument("--watch", action="store_true",
                   help="Keep running and copy new clips as they appear.")
    p.add_argument("--interval", type=float, default=30.0,
                   help="Seconds between checks with --watch. Default: 30")
    args = p.parse_args()
    if not args.to:
        p.error("say where to copy to with --to (or set $SONGBOX_UPLOAD_TO)")
    if args.animal:
        args.src = args.src or os.path.join(DEFAULT_OUTDIR, args.animal)
        if args.animal == DEFAULT_ANIMAL and os.path.isdir(args.to):
            os.makedirs(os.path.join(args.to, args.animal), exist_ok=True)
        if not os.path.isdir(os.path.join(args.to, args.animal)):
            raise SystemExit(f"There's no folder for {args.animal!r} in {args.to}.")
        args.to = os.path.join(args.to, args.animal, "songbox")
    args.src = args.src or DEFAULT_OUTDIR

    if not args.watch:
        try:
            n = upload_pending(args.src, args.to, args.delete)
        except OSError as e:
            raise SystemExit(f"Couldn't copy: {e}")
        print(f"Copied {n} file(s) to {args.to}")
        return
    print(f"Copying new clips from {args.src} to {args.to}. Press Ctrl+C to stop.")
    stop = start_uploader(args.src, args.to, args.interval, args.delete)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        stop()


if __name__ == "__main__":
    main()
