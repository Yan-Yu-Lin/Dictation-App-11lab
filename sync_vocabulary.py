"""Push the Mac's validated vocabulary and replacements to jason, manually or via launchd."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys

from vocabulary import parse_keyterms, parse_library

SCRIPT = Path(__file__).resolve()
KEYTERMS = SCRIPT.with_name("keyterms.json")
LIBRARY = SCRIPT.with_name("keyterm_library.json")
REPLACEMENTS = SCRIPT.with_name("character_replacements.json")
LABEL = "dev.arthurlin.dictation.sync-vocabulary"

# Only the expected digest and a fixed file name travel as arguments. SSH stdin
# is data, never shell input. An interrupted stream can look like a clean EOF to cat.
RECEIVE = """\
case "$2" in arthur-pixel.json|replacements.json) ;; *) exit 2 ;; esac
cd /srv/dictate-gw/vocabulary
tmp=$(mktemp ".$2.XXXXXXXX")
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
printf '%s  %s\\n' "$1" "$tmp" | sha256sum --check --status
chmod 0640 "$tmp"
mv -fT "$tmp" "$2"
"""


def vocabulary_payload() -> bytes:
    terms = parse_keyterms(KEYTERMS.read_text(encoding="utf-8"))
    library = parse_library(LIBRARY.read_text(encoding="utf-8"))
    snapshot = {**terms, "keyterm_library": library.prompts, "name_spellings": library.spellings}
    return json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def replacements_payload() -> bytes:
    """Same rules as settings.py: an object of non-empty string keys to string values."""
    data = json.loads(REPLACEMENTS.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and k and isinstance(v, str) for k, v in data.items()
    ):
        raise ValueError("invalid character replacements")
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


# (what, remote file name, payload, state file suffix). The vocabulary keeps its
# original state file so upgrading does not force a resend.
TARGETS = (
    ("Vocabulary", "arthur-pixel.json", vocabulary_payload, ""),
    ("Replacements", "replacements.json", replacements_payload, ".replacements"),
)
INVALID = {
    "Vocabulary": "check keyterms.json and keyterm_library.json",
    "Replacements": "check character_replacements.json",
}


def push(what: str, remote: str, make_payload, suffix: str, force: bool) -> None:
    cache = Path.home() / "Library" / "Caches"
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / f"{LABEL}{suffix}.sha256").open("a+b") as state:
        # Serialize manual and launchd pushes, including reading the sources.
        fcntl.flock(state, fcntl.LOCK_EX)
        data = make_payload()
        digest = hashlib.sha256(data).hexdigest()
        state.seek(0)
        if not force and state.read() == digest.encode("ascii"):
            print(f"{what} unchanged.")
            return

        # A lost SSH acknowledgement leaves the remote version unknown.
        state.truncate(0)
        command = shlex.join(["/bin/sh", "-ec", RECEIVE, "sync-vocabulary", digest, remote])
        subprocess.run(
            [
                "/usr/bin/ssh", "-T",
                "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=10",
                "-o", "ClearAllForwardings=yes",
                "-l", "jason",
                "jason-ts", command,
            ],
            input=data, check=True, timeout=45,
        )
        state.write(digest.encode("ascii"))
        print(f"{what} synced to jason.")


def sync(force: bool) -> int:
    """An invalid file only skips its own push; network errors stop the run."""
    status = 0
    for what, remote, make_payload, suffix in TARGETS:
        try:
            push(what, remote, make_payload, suffix, force)
        except (ValueError, RecursionError):
            print(f"Invalid {what.lower()}; {INVALID[what]}.", file=sys.stderr)
            status = 1
    return status


def install() -> None:
    for what, _, make_payload, _ in TARGETS:
        try:  # Refuse invalid or missing inputs before replacing an existing job.
            make_payload()
        except (ValueError, RecursionError):
            raise ValueError(f"Invalid {what.lower()}; {INVALID[what]}.") from None
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    path = agents / f"{LABEL}.plist"
    job = {
        "Label": LABEL,
        # Do not resolve the venv interpreter symlink to the base Python.
        "ProgramArguments": [os.path.abspath(sys.executable), str(SCRIPT)],
        "WatchPaths": [str(KEYTERMS), str(LIBRARY), str(REPLACEMENTS)],
        "RunAtLoad": True,
        "StartInterval": 300,
    }
    path.write_bytes(plistlib.dumps(job))
    domain = f"gui/{os.getuid()}"
    subprocess.run(
        ["/bin/launchctl", "bootout", f"{domain}/{LABEL}"],
        stderr=subprocess.DEVNULL,  # Not loaded on first install.
    )
    subprocess.run(["/bin/launchctl", "bootstrap", domain, str(path)], check=True)
    print(f"Loaded {LABEL}.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--force", action="store_true", help="push even if unchanged")
    actions.add_argument("--install", action="store_true", help="install and load the LaunchAgent")
    args = parser.parse_args()
    try:
        if args.install:
            install()
        else:
            return sync(args.force)
    except (ValueError, RecursionError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except OSError as exc:
        print(exc, file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"{exc.cmd[0]} exited with status {exc.returncode}.", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired as exc:
        print(f"{exc.cmd[0]} timed out.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
