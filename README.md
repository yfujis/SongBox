# SongBox

Sound-triggered audio and video recorder for a Raspberry Pi 5 with a USB
microphone and a Pi camera (Camera Module 3 Wide NoIR).

| Script | What it does |
| --- | --- |
| `code/songbox/av_recorder.py` | Records a WAV and an MP4 (video + audio) whenever it hears a sound, with a live view at `http://<pi>:8000/` |
| `code/songbox/threshold_recorder.py` | Audio-only version |
| `code/songbox/camera_stream.py` | Live camera view only |

Only one program can use the camera at a time.

## Setup

The camera libraries come from Raspberry Pi OS (they can't be installed from
PyPI), so the Python environment uses the system Python and can see its packages.

```sh
sudo apt install -y python3-picamera2 python3-av python3-numpy ffmpeg alsa-utils
curl -LsSf https://astral.sh/uv/install.sh | sh     # installs uv
uv venv --system-site-packages --python /usr/bin/python3
uv sync
```

If you ever delete `.venv`, recreate it with the `uv venv` line above before
running `uv sync`; otherwise the environment can't see the camera libraries.
Don't `uv add` numpy, av or picamera2 — use the apt versions.

## Running

```sh
cd code/songbox
uv run av_recorder.py --monitor          # watch sound levels to pick a threshold
uv run av_recorder.py --threshold -25    # record; clips go to data/recordings
```

Run any script with `--help` to see all options.
