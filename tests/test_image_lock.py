"""The committed image lock (what a plain `docker build .` installs) must stay hash-locked."""
import re
from pathlib import Path

IMAGE = Path(__file__).resolve().parent.parent / "image"


def _entries(text):
    text = text.replace("\\\n", " ")
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def test_every_package_is_pinned_with_hashes():
    entries = _entries((IMAGE / "requirements.lock").read_text())
    assert entries
    for entry in entries:
        assert re.match(r"^[A-Za-z0-9_.\-]+(\[[^\]]*\])?==[0-9][^ ;]* ", entry), entry
        assert len(re.findall(r"--hash=sha256:[0-9a-f]{64}", entry)) >= 1, entry
        assert "://" not in entry and " @ " not in entry, entry


def test_lock_has_the_tools_the_image_needs():
    names = {e.split("==")[0].lower() for e in _entries((IMAGE / "requirements.lock").read_text())}
    assert {"yt-dlp", "yt-dlp-ejs", "curl-cffi", "deno", "pip", "setuptools"} <= names


def test_lock_tools_are_hash_locked():
    entries = _entries((IMAGE / "lock-tools.txt").read_text())
    assert any(e.startswith("uv==") for e in entries)
    assert all("--hash=sha256:" in e for e in entries)
