"""The public Manabrew origin must remain isolated from commonThing."""
from pathlib import Path
import re
import yaml

REPO = Path(__file__).resolve().parents[3]


def test_manabrew_frontdoor_uses_only_dedicated_socket():
    caddy = (REPO / "infra/caddy/Caddyfile.vps").read_text()
    block = re.search(r"(?ms)^https://magic\.commonthing\.net \{\n(.*?)^\}", caddy)
    assert block is not None
    site = block.group(1)
    assert "reverse_proxy unix//run/manabrew-frontdoor/http.sock" in site
    assert site.count("reverse_proxy") == 1
    assert "import app_common" not in site
    assert "import api_common" not in site
    assert 'respond "Manabrew unavailable" 503' in site


def test_manabrew_socket_mount_is_read_only_without_new_network():
    compose = yaml.safe_load(
        (REPO / "infra/compose/compose.vps.override.yml").read_text()
    )
    caddy = compose["services"]["caddy"]
    assert "/var/lib/manabrew-frontdoor:/run/manabrew-frontdoor:ro" in caddy["volumes"]
    assert set(caddy["networks"]) == {"ingress"}
    assert all(
        "/run/manabrew-frontdoor" not in str(service.get("volumes", []))
        for name, service in compose["services"].items()
        if name != "caddy"
    )
