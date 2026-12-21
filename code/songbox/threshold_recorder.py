#!/usr/bin/env python3
"""
Sound-triggered recorder for the SongBox Raspberry Pi.

Listens to a USB microphone all the time and saves a WAV clip whenever the
sound gets louder than a threshold. Each clip includes a little audio from
just before the trigger (so the start of the sound isn't cut off) and keeps
recording until it has been quiet for a couple of seconds.

Quick start (run these in the Pi's terminal, from this folder):
    arecord -l                                          # find the mic's card number
    uv run threshold_recorder.py --device plughw:1,0 --monitor   # watch levels
    uv run threshold_recorder.py --device plughw:1,0 --threshold -35 --animal NAME
Defaults (animal, mic, upload folder, ...) can be set in SongBox/songbox.toml.
Stop with q (or Ctrl+C); a clip in progress is saved first.
Clips are saved in SongBox/data/recordings/NAME by default.
"""

import argparse
import atexit
import collections
import datetime as dt
import math
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import termios
import threading
import tty
import wave

import numpy as np

import config

CHUNK_SECONDS = 0.05  # analyse the sound in 50 ms pieces
SAMPLE_WIDTH = 2      # 16-bit audio
# SongBox/data/recordings, wherever this script is run from.
DEFAULT_ANIMAL = "TestAnimal"
DEFAULT_OUTDIR = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", "recordings"))


def parse_args():
    p = argparse.ArgumentParser(
        description="Record audio clips whenever sound goes above a threshold.")
    p.add_argument("--device", default="plughw:1,0",
                   help="Microphone to use (find it with `arecord -l`). "
                        "Card 1 -> plughw:1,0. Default: plughw:1,0")
    p.add_argument("--rate", type=int, default=48000,
                   help="Sample rate in Hz. Default: 48000")
    p.add_argument("--threshold", type=float, default=-35.0,
                   help="Trigger level in dBFS. 0 is the loudest possible; "
                        "more negative = more sensitive. Default: -35")
    p.add_argument("--pre", type=float, default=1.0,
                   help="Seconds of audio to keep from before the trigger. Default: 1.0")
    p.add_argument("--post", type=float, default=2.0,
                   help="Stop a clip after this many seconds of quiet. Default: 2.0")
    p.add_argument("--min-length", type=float, default=0.2,
                   help="Ignore sounds shorter than this many seconds. Default: 0.2")
    p.add_argument("--max-length", type=float, default=300.0,
                   help="Start a new file after this many seconds. Default: 300")
    p.add_argument("--outdir", default=DEFAULT_OUTDIR,
                   help="Folder to save clips in on the Pi. "
                        "Default: SongBox/data/recordings/<animal>")
    p.add_argument("--animal", default=DEFAULT_ANIMAL,
                   help="Name of the animal being recorded. Clips are kept on the Pi in "
                        "<outdir>/<animal>/ and uploaded to <upload-to>/<animal>/songbox/. "
                        f"Default: {DEFAULT_ANIMAL} (for tests)")
    p.add_argument("--upload-to",
                   help="Folder with one subfolder per animal (e.g. on a mounted network "
                        "drive); clips are copied to <upload-to>/<animal>/songbox/<date>/ "
                        "in the background. Default: upload_to in songbox.toml, if set")
    p.add_argument("--delete-after-upload", action="store_true",
                   help="Delete clips from the Pi once they're copied to --upload-to.")
    p.add_argument("--monitor", action="store_true",
                   help="Only show live sound levels (no recording), "
                        "to help choose a threshold.")
    config.apply(p)
    return p.parse_args()


def level_dbfs(chunk):
    """Loudness of a chunk of 16-bit audio, in dBFS (0 = maximum)."""
    x = np.frombuffer(chunk, dtype="<i2").astype(np.float64)
    if x.size == 0:
        return -120.0
    x -= x.mean()  # remove any DC offset from cheap USB mics
    rms = math.sqrt(float(np.mean(x * x)))
    if rms < 1.0:
        return -120.0
    return 20.0 * math.log10(rms / 32768.0)


def meter(level, threshold, width=40, floor=-90.0):
    """A text level meter like:  -42.3 dBFS [#########       |        ]"""
    def pos(db):
        db = min(max(db, floor), 0.0)
        return int(round((db - floor) / -floor * width))
    filled = pos(level)
    mark = min(pos(threshold), width - 1)
    bar = ["#" if i < filled else " " for i in range(width)]
    bar[mark] = "|"
    flag = "LOUD" if level >= threshold else "    "
    return f"\r{level:7.1f} dBFS [{''.join(bar)}] {flag}"


def read_exactly(stream, n):
    """Read n bytes from the microphone stream (fewer only if it ended)."""
    buf = bytearray()
    while len(buf) < n:
        part = stream.read(n - len(buf))
        if not part:
            break
        buf.extend(part)
    return bytes(buf)


def write_wav(path, chunks, rate):
    tmp = path + ".part"
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(SAMPLE_WIDTH)
        w.setframerate(rate)
        w.writeframes(b"".join(chunks))
    os.replace(tmp, path)  # only show the file once it's complete


def save_clip(chunks, start_time, rate, outdir, prefix):
    seconds = len(chunks) * CHUNK_SECONDS
    name = f"{prefix}_{start_time.strftime('%Y%m%d_%H%M%S_%f')[:-3]}.wav"
    path = os.path.join(outdir, name)
    # Save in the background so listening doesn't pause while writing.
    threading.Thread(target=write_wav, args=(path, chunks, rate)).start()
    print(f"  saved {name} ({seconds:.1f} s)", flush=True)


def setup_animal(args):
    """Work out where clips for this animal go, and check the upload folder.
    Sets args.outdir and args.upload_dest; returns the file name prefix."""
    prefix = socket.gethostname()
    args.upload_dest = None
    animal = args.animal
    if animal is not None:
        animal = animal.strip()
        if not animal or animal.startswith(".") or any(c in animal for c in "/\\:"):
            sys.exit(f"--animal {args.animal!r} isn't a usable folder name.")
        if args.outdir == DEFAULT_OUTDIR:
            args.outdir = os.path.join(DEFAULT_OUTDIR, animal)
        prefix = f"{animal}_{prefix}"
    if args.upload_to:
        if animal is None:
            sys.exit("Uploading needs to know which animal this is: add --animal NAME "
                     "(or --upload-to '' to not upload).")
        from uploader import is_available
        os.makedirs(args.outdir, exist_ok=True)
        if is_available(args.outdir, args.upload_to):
            os.makedirs(os.path.join(args.upload_to, animal, "songbox"), exist_ok=True)
        args.upload_dest = os.path.join(args.upload_to, animal, "songbox")
    return prefix


STOP_KEY = "q"


def watch_stop_key(stop):
    """Set `stop` when STOP_KEY is pressed (no Enter needed)."""
    if not sys.stdin.isatty():
        return
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)

    def restore():
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        except termios.error:
            pass  # the terminal was closed

    atexit.register(restore)
    tty.setcbreak(fd)  # read single keys; Ctrl+C still works

    def watch():
        while not stop.is_set():
            ready, _, _ = select.select([fd], [], [], 0.2)
            if ready and os.read(fd, 1).decode(errors="ignore").lower() == STOP_KEY:
                stop.set()

    threading.Thread(target=watch, daemon=True).start()


def handle_stop_signals():
    """Make the stop key, Ctrl+C, `kill` and closing the terminal ask the
    recorder to stop, rather than interrupting it, so a clip in progress is
    always saved. Returns an Event that is set once a stop has been asked for."""
    stop = threading.Event()

    def handler(signum, frame):
        if signum == signal.SIGHUP:
            # The terminal is gone; printing to it would fail and abort saving.
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.dup2(devnull, sys.stderr.fileno())
        stop.set()

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, handler)
    watch_stop_key(stop)
    return stop


def start_mic(args):
    cmd = ["arecord", "-q", "-D", args.device, "-f", "S16_LE",
           "-r", str(args.rate), "-c", "1", "-t", "raw"]
    # In its own session, so Ctrl+C reaches only us; we stop the mic ourselves
    # after reading the last of the audio.
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, start_new_session=True)


def wait_for_saves():
    """Wait for clips that are still being written in the background."""
    others = [t for t in threading.enumerate()
              if t is not threading.current_thread() and not t.daemon]
    if others:
        print("Finishing saving clips...", flush=True)
    for t in others:
        t.join()


def start_upload(args):
    """Start copying clips to args.upload_dest in the background, if it's set.
    Returns a function to call when stopping."""
    if not args.upload_dest:
        return lambda: None
    from uploader import start_uploader
    stop = start_uploader(args.outdir, args.upload_dest, delete=args.delete_after_upload)

    def finish():
        # Let clips that are still being saved finish, then do a last copy.
        wait_for_saves()
        print("Copying the last clips...", flush=True)
        stop()
    return finish

def print_summary(args, extra=()):
    """Show where clips will go, so it can be checked before recording starts."""
    rows = [("Animal", args.animal), ("Saving to", args.outdir)]
    if args.upload_dest:
        from uploader import is_available
        rows.append(("Uploading to", args.upload_dest))
        if not is_available(args.outdir, args.upload_dest):
            rows.append(("", "WARNING: drive not connected; will copy once it's back"))
        if args.delete_after_upload:
            rows.append(("", "(clips are deleted from the Pi once copied)"))
    else:
        rows.append(("Uploading to", "nowhere (no upload_to set)"))
    rows += [("Microphone", args.device), ("Threshold", f"{args.threshold:g} dBFS"), *extra]
    line = "=" * 60
    print(line)
    for name, value in rows:
        print(f"  {name + ':' if name else '':<14}{value}")
    print(line)
    print(f"Press {STOP_KEY} to stop (Ctrl+C also works).\n", flush=True)


def main():
    args = parse_args()
    chunk_bytes = int(args.rate * CHUNK_SECONDS) * SAMPLE_WIDTH
    pre_chunks = max(0, round(args.pre / CHUNK_SECONDS))
    post_chunks = max(1, round(args.post / CHUNK_SECONDS))
    min_chunks = max(1, round(args.min_length / CHUNK_SECONDS))
    max_chunks = max(1, round(args.max_length / CHUNK_SECONDS))
    prefix = socket.gethostname()
    stop = handle_stop_signals()

    if not args.monitor:
        prefix = setup_animal(args)
        os.makedirs(args.outdir, exist_ok=True)
        finish_upload = start_upload(args)

    try:
        mic = start_mic(args)
    except FileNotFoundError:
        sys.exit("`arecord` isn't installed. Run: sudo apt install -y alsa-utils")

    if args.monitor:
        print(f"Monitoring {args.device}. The | marks the threshold "
              f"({args.threshold:g} dBFS). Press {STOP_KEY} to stop.\n")
    else:
        print_summary(args, [("Recording", "audio only")])

    ring = collections.deque(maxlen=pre_chunks)  # audio from just before a trigger
    clip = []
    recording = False
    active_chunks = 0   # chunks since the trigger
    quiet_run = 0       # consecutive quiet chunks while recording
    clip_start = None

    def finish_clip():
        nonlocal clip, recording, active_chunks, quiet_run
        sound_chunks = active_chunks - quiet_run
        if sound_chunks >= min_chunks:
            save_clip(clip, clip_start, args.rate, args.outdir, prefix)
        else:
            print("  (too short, discarded)", flush=True)
        clip, recording, active_chunks, quiet_run = [], False, 0, 0

    try:
        while not stop.is_set():
            chunk = read_exactly(mic.stdout, chunk_bytes)
            if len(chunk) < chunk_bytes:
                if stop.is_set():
                    break
                print("\nThe microphone stopped sending audio.")
                print("Check it's plugged in, and that --device matches "
                      "`arecord -l` (card 1 -> plughw:1,0).")
                break

            level = level_dbfs(chunk)
            loud = level >= args.threshold

            if args.monitor:
                sys.stdout.write(meter(level, args.threshold))
                sys.stdout.flush()
                continue

            if not recording:
                if loud:
                    recording = True
                    clip = list(ring) + [chunk]
                    ring.clear()
                    active_chunks, quiet_run = 1, 0
                    clip_start = dt.datetime.now() - dt.timedelta(
                        seconds=len(clip) * CHUNK_SECONDS)
                    print(f"{dt.datetime.now():%H:%M:%S} sound detected "
                          f"({level:.1f} dBFS), recording...", flush=True)
                else:
                    ring.append(chunk)
            else:
                clip.append(chunk)
                active_chunks += 1
                quiet_run = 0 if loud else quiet_run + 1
                if quiet_run >= post_chunks or active_chunks >= max_chunks:
                    finish_clip()
                    free_mb = shutil.disk_usage(args.outdir).free / 1e6
                    if free_mb < 500:
                        print(f"  WARNING: only {free_mb:.0f} MB of space left "
                              "on the Pi.", flush=True)
    finally:
        if recording and clip:
            print("\nStopping; saving the clip in progress...", flush=True)
            finish_clip()
        mic.terminate()
        if not args.monitor:
            finish_upload()
            wait_for_saves()
        print("\nStopped.")


if __name__ == "__main__":
    main()
