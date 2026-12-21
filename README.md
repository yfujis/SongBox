# SongBox

Sound-triggered audio and video recorder for a Raspberry Pi 5 with a USB
microphone and a Pi camera (Camera Module 3 Wide NoIR).

| Script | What it does |
| --- | --- |
| `code/songbox/av_recorder.py` | Records a WAV and an MP4 (video + audio) whenever it hears a sound, with a live view at `http://<pi>:8000/` |
| `code/songbox/threshold_recorder.py` | Audio-only version |
| `code/songbox/camera_stream.py` | Live camera view only |
| `code/songbox/config.py` | Reads local settings from `songbox.toml` |
| `code/songbox/uploader.py` | Copies finished clips to another folder, e.g. a network drive |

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
uv run av_recorder.py --threshold -25 --animal BirdA   # record one animal
```

Clips go to `data/recordings/<animal>/` and are named `<animal>_<host>_<time>`.
Without `--animal`, the animal is `TestAnimal` (or the `animal` set in
[`songbox.toml`](#settings-file)).

Press `q` to stop a recorder (Ctrl+C also works). A clip that is still being
recorded is saved first, and so is one in progress when the terminal is closed
or the program is stopped with `kill`.

Run any script with `--help` to see all options.

## Settings file

Settings that belong to this machine (which animal, where the network drive
is, which microphone, ...) go in `songbox.toml` in the top SongBox folder.
That file is in `.gitignore`, so it stays on the Pi and is never pushed to
GitHub. Start from the example, which lists every setting:

```sh
cp songbox.example.toml songbox.toml
nano songbox.toml
```

For example:

```toml
animal = "BirdA"
upload_to = "/mnt/research/Subjects"
device = "plughw:CARD=Microphone,DEV=0"
threshold = -25.0
```

Setting names match the command-line options (`--upload-to` is `upload_to`).
Values in `songbox.toml` replace the built-in defaults, and options typed on the
command line still win, so `uv run av_recorder.py --animal BirdB` records BirdB
for that run only. To use a settings file somewhere else, set
`SONGBOX_CONFIG=/path/to/file.toml`.

## Saving to a network drive

Clips are always saved on the Pi first, then copied in the background to
`<upload-to>/<animal>/songbox/<date>/`, where `<upload-to>` holds one folder
per animal, so a network outage never loses a recording. If the drive is
unavailable the recorder prints a warning and catches up once it's back.

1. Mount the share (Windows `\\SERVER\SHARE` becomes `//SERVER/SHARE`).
   Keep your login in a private file outside the repo. Create it in an editor
   (so the password doesn't end up in your shell history) with two lines,
   `username=YOUR_USER` and `password=YOUR_PASSWORD`:

   ```sh
   nano ~/.smbcredentials && chmod 600 ~/.smbcredentials
   sudo mkdir -p /mnt/research
   echo "//SERVER/SHARE /mnt/research cifs credentials=$HOME/.smbcredentials,uid=$(id -u),gid=$(id -g),vers=3.0,_netdev,nofail,x-systemd.automount 0 0" | sudo tee -a /etc/fstab
   sudo systemctl daemon-reload && sudo mount /mnt/research && ls /mnt/research
   ```

2. Set `upload_to = "/mnt/research/Subjects"` in `songbox.toml` (see
   [Settings file](#settings-file)), or give it for one run:

   ```sh
   uv run av_recorder.py --threshold -25 --animal BirdA --upload-to /mnt/research/Subjects
   ```

   The animal's folder (`/mnt/research/Subjects/BirdA/songbox`) is created if it
   doesn't exist yet, so check the spelling (capitals matter) to avoid
   creating a stray folder.
   Add `--delete-after-upload` to free space on the Pi once each copy is verified.
   To copy clips recorded earlier: `uv run uploader.py --animal BirdA`
   (it uses `upload_to` from `songbox.toml`, or add `--to FOLDER`).

