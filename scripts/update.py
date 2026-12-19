"""Prepare a Home Assistant update for a stable Music Assistant server tag."""

import argparse
import json
import re
from pathlib import Path
from urllib.request import Request, urlopen

APP = Path(__file__).resolve().parents[1] / "smarter_jellyfin"
RELEASES = "https://api.github.com/repos/music-assistant/server/releases/latest"
BASE = "ghcr.io/music-assistant/server:"


def latest() -> str:
    """Get the upstream stable release, excluding prereleases and drafts."""
    request = Request(RELEASES, headers={"Accept": "application/vnd.github+json"})
    with urlopen(request, timeout=30) as resp:
        data = json.load(resp)
    if data["draft"] or data["prerelease"]:
        raise ValueError("Expected a stable release")
    return data["tag_name"].removeprefix("v")


def prepare(app: Path, version: str) -> bool:
    """Set a newer base version or increment the provider-only revision."""
    config_file = app / "config.yaml"
    docker_file = app / "Dockerfile"
    notes_file = app / "CHANGELOG.md"
    config = config_file.read_text(encoding="utf-8")
    docker = docker_file.read_text(encoding="utf-8")
    notes = notes_file.read_text(encoding="utf-8")
    old, rev = re.findall(r'^version: "([0-9]+\.[0-9]+\.[0-9]+)\.([0-9]+)"$', config, re.MULTILINE)[
        0
    ]
    if (
        docker.splitlines()[0] != f"FROM {BASE}{old}"
        or f'io.hass.version="{old}.{rev}"' not in docker
    ):
        raise ValueError("Base image and app version disagree")
    if version == "revision":
        version, release = old, f"{old}.{int(rev) + 1}"
        note = "Publish the current Smarter Jellyfin provider with the same Music Assistant server."
    else:
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise ValueError("Expected a numeric stable tag like 2.11.1")
        if old == version:
            print(f"Already on Music Assistant {old}. No update needed.")
            return False
        if tuple(map(int, version.split("."))) < tuple(map(int, old.split("."))):
            raise ValueError("Refusing to downgrade the server")
        release = f"{version}.1"
        note = f"Update to [Music Assistant {version}](https://github.com/music-assistant/server/releases/tag/{version})."

    config = config.replace(f'version: "{old}.{rev}"', f'version: "{release}"')
    docker = docker.replace(f"FROM {BASE}{old}", f"FROM {BASE}{version}")
    docker = docker.replace(f'io.hass.version="{old}.{rev}"', f'io.hass.version="{release}"')
    config_file.write_text(config, encoding="utf-8")
    docker_file.write_text(docker, encoding="utf-8")
    notes_file.write_text(f"## {release}\n\n{note}\n\n{notes}", encoding="utf-8")
    print(f"Prepared Smarter Jellyfin {release}")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "version", nargs="?", default="latest", help="latest, revision, or a stable tag"
    )
    target = parser.parse_args().version
    prepare(APP, latest() if target == "latest" else target)
