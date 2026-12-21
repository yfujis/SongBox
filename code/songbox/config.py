"""Local settings from songbox.toml (see songbox.example.toml).

songbox.toml sits in the top SongBox folder and is not shared on GitHub, so
it's the place for this machine's settings, such as where the network drive
is. Its values replace the scripts' built-in defaults; options given on the
command line still win. Set $SONGBOX_CONFIG to use a different file.
"""
import os
import sys
import tomllib

CONFIG_PATH = os.environ.get("SONGBOX_CONFIG") or os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "songbox.toml"))


def load():
    """Settings as a dict with option names as keys (upload-to -> upload_to)."""
    try:
        with open(CONFIG_PATH, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        sys.exit(f"Couldn't read {CONFIG_PATH}: {e}")
    return {k.replace("-", "_"): v for k, v in data.items()}


def apply(parser, aliases=None):
    """Use settings from songbox.toml as defaults for `parser`'s options.
    `aliases` maps a setting name to an option with a different name here."""
    aliases = aliases or {}
    options = {a.dest for a in parser._actions}
    defaults = {}
    for key, value in load().items():
        dest = aliases.get(key, key)
        if dest in options:
            defaults[dest] = value
    parser.set_defaults(**defaults)
    parser.epilog = f"Defaults can be changed in {CONFIG_PATH}."
