#!/usr/bin/env python3
"""
Sound-triggered audio + video recorder for the SongBox Raspberry Pi.

Listens to the USB microphone all the time (same trigger logic as
threshold_recorder.py). When the sound gets louder than the threshold it saves:
    <host>_<time>.wav   the audio clip, exactly as threshold_recorder.py would
    <host>_<time>.mp4   video of the same moment with that audio, trimmed so it
                        starts and ends exactly when the WAV does

The camera keeps the last few seconds of video in memory, so the video starts
before the trigger just like the audio does. While it runs, a live view is
available at http://<pi-address>:8000/ (only one program can use the camera,
so stop camera_stream.py first).

Quick start (run these in the Pi's terminal, from this folder):
    uv run av_recorder.py --monitor          # watch levels, pick a threshold
    uv run av_recorder.py --threshold -35 --animal NAME
Defaults (animal, mic, upload folder, ...) can be set in SongBox/songbox.toml.
Stop with Ctrl+C. Clips are saved in SongBox/data/recordings/NAME by default.
"""

import argparse
import collections
import datetime as dt
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

from picamera2 import Picamera2
from picamera2.encoders import H264Encoder, JpegEncoder
from picamera2.outputs import FileOutput, Output, PyavOutput

import config
from threshold_recorder import (CHUNK_SECONDS, DEFAULT_ANIMAL, DEFAULT_OUTDIR, SAMPLE_WIDTH,
                                level_dbfs, meter, read_exactly, setup_animal, start_upload, write_wav)


def parse_args():
    p = argparse.ArgumentParser(
        description="Record audio and video clips whenever sound goes above a threshold.")
    p.add_argument("--device", default="plughw:CARD=Microphone,DEV=0",
                   help="Microphone to use (find it with `arecord -l`). "
                        "Default: plughw:CARD=Microphone,DEV=0 (the USB lavalier mic)")
    p.add_argument("--rate", type=int, default=48000,
                   help="Audio sample rate in Hz. Default: 48000")
    p.add_argument("--threshold", type=float, default=-35.0,
                   help="Trigger level in dBFS. 0 is the loudest possible; "
                        "more negative = more sensitive. Default: -35")
    p.add_argument("--pre", type=float, default=1.0,
                   help="Seconds to keep from before the trigger. Default: 1.0")
    p.add_argument("--post", type=float, default=2.0,
                   help="Stop a clip after this many seconds of quiet. Default: 2.0")
    p.add_argument("--min-length", type=float, default=0.2,
                   help="Ignore sounds shorter than this many seconds. Default: 0.2")
    p.add_argument("--max-length", type=float, default=300.0,
                   help="Start a new file after this many seconds. Default: 300")
    p.add_argument("--outdir", default=DEFAULT_OUTDIR,
                   help="Folder to save clips in on the Pi. "
                        "Default: SongBox/data/recordings/<animal>")
    p.add_argument("--size", default="1280x720",
                   help="Video size WIDTHxHEIGHT. Default: 1280x720")
    p.add_argument("--fps", type=int, default=30, help="Video frame rate. Default: 30")
    p.add_argument("--color", action="store_true",
                   help="Record in color (default is grayscale).")
    p.add_argument("--stream-port", type=int, default=8000,
                   help="Port for the live view web page; 0 turns it off. Default: 8000")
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


class VideoBuffer(Output):
    """Receives encoded H.264 frames, always keeps the last few seconds of them,
    and copies them into an MP4 file while a clip is being recorded.

    Unlike picamera2's CircularOutput2, frames stay in the buffer after being
    written, so a clip that starts soon after another still gets its lead-in."""

    def __init__(self, buffer_seconds):
        super().__init__()
        self.buffer_us = buffer_seconds * 1e6
        self.frames = collections.deque()  # (frame, keyframe, timestamp, packet)
        self.streams = []
        self.file = None
        self.first_us = None   # timestamp of the file's first frame
        self.latest_us = -1
        self.condition = threading.Condition()

    def _add_stream(self, encoder_stream, codec_name, **kwargs):
        # Called by the encoder when it starts; each new MP4 needs these.
        self.streams.append((encoder_stream, codec_name, kwargs))

    def _write(self, frame, keyframe, timestamp, packet):
        if self.first_us is None:
            if not keyframe:
                return  # a video file has to begin with a keyframe
            self.first_us = timestamp
        self.file.outputframe(frame, keyframe, timestamp - self.first_us, packet)

    def outputframe(self, frame, keyframe=True, timestamp=None, packet=None, audio=False):
        with self.condition:
            self.frames.append((frame, keyframe, timestamp, packet))
            while timestamp - self.frames[0][2] > self.buffer_us:
                self.frames.popleft()
            if self.file:
                self._write(frame, keyframe, timestamp, packet)
            self.latest_us = timestamp
            self.condition.notify_all()

    def open(self, path, from_us):
        """Start writing to `path`, beginning at the last keyframe at or before
        timestamp `from_us` (or the earliest one available)."""
        out = PyavOutput(path)
        out.start()
        for args in self.streams:
            out._add_stream(args[0], args[1], **args[2])
        with self.condition:
            frames = list(self.frames)
            keys = [i for i, f in enumerate(frames) if f[1]]
            before = [i for i in keys if frames[i][2] <= from_us]
            start = before[-1] if before else (keys[0] if keys else len(frames))
            self.file, self.first_us = out, None
            for frame, keyframe, timestamp, packet in frames[start:]:
                self._write(frame, keyframe, timestamp, packet)

    def close(self, until_us, timeout=1.0):
        """Wait (briefly) until frames up to `until_us` have arrived, then close
        the file. Returns the timestamp of its first frame, or None if empty."""
        with self.condition:
            self.condition.wait_for(lambda: self.latest_us >= until_us, timeout)
            out, self.file = self.file, None
        out.stop()
        return self.first_us


class Camera:
    """Keeps a rolling buffer of H.264 video and saves it to MP4 on request."""

    def __init__(self, size, fps, pre_seconds, color, stream_port):
        self.cam = Picamera2()
        controls = {"FrameRate": fps}
        if not color:
            controls["Saturation"] = 0.0
        self.cam.configure(self.cam.create_video_configuration(
            main={"size": size}, controls=controls))

        # A clip must begin on a keyframe (one per second), so keep an extra
        # second to be sure there's one at least --pre before the trigger.
        self.encoder = H264Encoder(bitrate=4_000_000, iperiod=fps)
        self.buffer = VideoBuffer(pre_seconds + 1.0)
        self.cam.start_recording(self.encoder, self.buffer)

        self.server = None
        if stream_port:
            import camera_stream
            self.cam.start_encoder(JpegEncoder(), FileOutput(camera_stream.output), name="main")
            self.server = camera_stream.Server(("", stream_port), camera_stream.Handler)
            threading.Thread(target=self.server.serve_forever, daemon=True).start()

    # Frame timestamps are microseconds since the encoder's first frame, on the
    # sensor clock, which is the same clock as time.monotonic().
    def _to_frame_us(self, t):
        return t * 1e6 - self.encoder.firsttimestamp

    def start_clip(self, path, from_time):
        """Start saving video to `path`, from just before monotonic time `from_time`."""
        self.buffer.open(path, self._to_frame_us(from_time))

    def stop_clip(self, until_time):
        """Finish the video once it reaches monotonic time `until_time`. Returns
        the monotonic time of its first frame, or None if no frames were written."""
        first_us = self.buffer.close(self._to_frame_us(until_time))
        if first_us is None:
            return None
        return (first_us + self.encoder.firsttimestamp) / 1e6

    def close(self):
        if self.server:
            self.server.shutdown()
        self.cam.stop_recording()
        self.cam.close()


def mux(video_tmp, wav_path, mp4_path, audio_offset, duration):
    """Combine the video and WAV into one MP4 that starts and ends exactly when
    the WAV does, so time t in the MP4 is time t in the WAV. audio_offset is how
    many seconds after the first video frame the audio starts (negative = before)."""
    # Cutting at an exact moment (not just at a keyframe) means re-encoding the
    # video. Do it gently so the live recording keeps up.
    v_args, filters = ["-i", video_tmp], []
    if audio_offset >= 0:
        v_args = ["-ss", f"{audio_offset:.3f}"] + v_args
    else:
        # Video started late (rare): hold its first frame until it catches up.
        filters = ["-vf", f"tpad=start_duration={-audio_offset:.3f}:start_mode=clone"]
    cmd = (["nice", "-n", "10", "ffmpeg", "-nostdin", "-loglevel", "error", "-y"] +
           v_args + ["-i", wav_path, "-map", "0:v", "-map", "1:a"] + filters +
           ["-t", f"{duration:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-threads", "2", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", mp4_path + ".part.mp4"])
    # Own session, so Ctrl+C in the terminal can't kill it before it finishes.
    result = subprocess.run(cmd, capture_output=True, text=True, start_new_session=True)
    if result.returncode == 0:
        os.replace(mp4_path + ".part.mp4", mp4_path)
        os.remove(video_tmp)
    else:
        print(f"  WARNING: couldn't combine audio and video "
              f"(ffmpeg exit {result.returncode}: {result.stderr.strip()}); "
              f"the video is kept as {os.path.basename(video_tmp)}", flush=True)


def save_av(chunks, audio_start, video_start, start_time, rate, outdir, prefix, video_tmp):
    base = f"{prefix}_{start_time.strftime('%Y%m%d_%H%M%S_%f')[:-3]}"
    wav_path = os.path.join(outdir, base + ".wav")
    mp4_path = os.path.join(outdir, base + ".mp4")
    seconds = len(chunks) * CHUNK_SECONDS

    def work():
        write_wav(wav_path, chunks, rate)
        if video_start is None:
            print(f"  WARNING: no video was captured for {base}", flush=True)
            if os.path.exists(video_tmp):
                os.remove(video_tmp)
            return
        mux(video_tmp, wav_path, mp4_path, audio_start - video_start, seconds)

    # Save in the background so listening doesn't pause while writing.
    threading.Thread(target=work).start()
    print(f"  saved {base}.wav + .mp4 ({seconds:.1f} s)", flush=True)


def main():
    args = parse_args()
    chunk_bytes = int(args.rate * CHUNK_SECONDS) * SAMPLE_WIDTH
    pre_chunks = max(0, round(args.pre / CHUNK_SECONDS))
    post_chunks = max(1, round(args.post / CHUNK_SECONDS))
    min_chunks = max(1, round(args.min_length / CHUNK_SECONDS))
    max_chunks = max(1, round(args.max_length / CHUNK_SECONDS))
    prefix = socket.gethostname()
    try:
        width, height = (int(v) for v in args.size.lower().split("x"))
    except ValueError:
        sys.exit("--size must look like 1280x720")

    # Stop cleanly (and save any clip in progress) on Ctrl+C or `kill`.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    camera = None
    if not args.monitor:
        prefix = setup_animal(args)
        os.makedirs(args.outdir, exist_ok=True)
        finish_upload = start_upload(args)
        try:
            camera = Camera((width, height), args.fps, args.pre, args.color, args.stream_port)
        except Exception as e:
            sys.exit(f"Couldn't start the camera ({e}).\n"
                     "Check `rpicam-hello --list-cameras`, and that no other program "
                     "(like camera_stream.py) is using it.")
        # Let the exposure settle and the video buffer fill before listening.
        time.sleep(args.pre + 1.0)

    cmd = ["arecord", "-q", "-D", args.device, "-f", "S16_LE",
           "-r", str(args.rate), "-c", "1", "-t", "raw"]
    try:
        mic = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    except FileNotFoundError:
        if camera:
            camera.close()
        sys.exit("`arecord` isn't installed. Run: sudo apt install -y alsa-utils")

    if args.monitor:
        print(f"Monitoring {args.device}. The | marks the threshold "
              f"({args.threshold:g} dBFS). Press Ctrl+C to stop.\n")
    else:
        print(f"Listening on {args.device}. Recording audio + video when louder than "
              f"{args.threshold:g} dBFS. Saving to {args.outdir}")
        if args.stream_port:
            print(f"Live view: http://{socket.gethostname()}.local:{args.stream_port}/")
        print("Press Ctrl+C to stop.\n", flush=True)

    # Each entry is (audio bytes, monotonic time the chunk arrived).
    ring = collections.deque(maxlen=pre_chunks)
    clip = []
    recording = False
    active_chunks = 0   # chunks since the trigger
    quiet_run = 0       # consecutive quiet chunks while recording
    clip_start = None
    video_tmp = None

    def audio_start_time(entries):
        # A chunk arrives a little after it was recorded, by a varying delay.
        # The earliest implied start time is the one with the least delay.
        return min(t - (i + 1) * CHUNK_SECONDS for i, (_, t) in enumerate(entries))

    def finish_clip():
        nonlocal clip, recording, active_chunks, quiet_run, video_tmp
        audio_start = audio_start_time(clip)
        video_start = camera.stop_clip(audio_start + len(clip) * CHUNK_SECONDS)
        sound_chunks = active_chunks - quiet_run
        if sound_chunks >= min_chunks:
            save_av([c for c, _ in clip], audio_start, video_start,
                    clip_start, args.rate, args.outdir, prefix, video_tmp)
        else:
            if os.path.exists(video_tmp):
                os.remove(video_tmp)
            print("  (too short, discarded)", flush=True)
        clip, recording, active_chunks, quiet_run, video_tmp = [], False, 0, 0, None

    try:
        while True:
            chunk = read_exactly(mic.stdout, chunk_bytes)
            arrived = time.monotonic()
            if len(chunk) < chunk_bytes:
                print("\nThe microphone stopped sending audio.")
                print("Check it's plugged in, and that --device matches `arecord -l`.")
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
                    clip = list(ring) + [(chunk, arrived)]
                    ring.clear()
                    active_chunks, quiet_run = 1, 0
                    clip_start = dt.datetime.now() - dt.timedelta(
                        seconds=len(clip) * CHUNK_SECONDS)
                    video_tmp = os.path.join(
                        args.outdir, f".video_{clip_start:%Y%m%d_%H%M%S_%f}.mp4")
                    camera.start_clip(video_tmp, audio_start_time(clip))
                    print(f"{dt.datetime.now():%H:%M:%S} sound detected "
                          f"({level:.1f} dBFS), recording...", flush=True)
                else:
                    ring.append((chunk, arrived))
            else:
                clip.append((chunk, arrived))
                active_chunks += 1
                quiet_run = 0 if loud else quiet_run + 1
                if quiet_run >= post_chunks or active_chunks >= max_chunks:
                    finish_clip()
                    free_mb = shutil.disk_usage(args.outdir).free / 1e6
                    if free_mb < 500:
                        print(f"  WARNING: only {free_mb:.0f} MB of space left "
                              "on the Pi.", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        # `uv run` passes Ctrl+C on to us as well, so a second one can arrive;
        # don't let it interrupt saving and shutting down the camera.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if recording and clip:
            print()
            finish_clip()
        mic.terminate()
        if camera:
            camera.close()
            finish_upload()
        print("\nStopped.")


if __name__ == "__main__":
    main()
