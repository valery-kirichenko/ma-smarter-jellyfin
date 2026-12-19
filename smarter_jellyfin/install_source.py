"""Install a separate provider into the app image. Never replace an existing source."""

import importlib
import importlib.metadata
import json
import shutil
import sysconfig
from pathlib import Path

from music_assistant_models.provider import ProviderManifest

domain = "smarter_jellyfin"
source = Path(__file__).with_name(domain)
destination = Path(sysconfig.get_path("purelib")) / "music_assistant" / "providers" / domain
manifest = ProviderManifest.from_dict(json.loads((source / "manifest.json").read_text("utf-8")))
if manifest.domain != domain or manifest.self_service:
    raise RuntimeError("Unexpected provider manifest")
for pin in manifest.requirements:
    package, version = pin.split("==")
    if importlib.metadata.version(package) != version:
        raise RuntimeError(f"Check Smarter Jellyfin compatibility before changing {pin}")
# copytree fails on a name collision. No upstream module is edited or overwritten.
shutil.copytree(source, destination)
importlib.invalidate_caches()
provider = importlib.import_module(f"music_assistant.providers.{domain}")
flow = importlib.import_module(f"music_assistant.providers.{domain}.setup_flow")
if provider.DOMAIN != domain or not callable(flow.run_setup):
    raise RuntimeError("Smarter Jellyfin did not load correctly")
