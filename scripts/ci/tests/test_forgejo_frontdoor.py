"""Forgejo is reachable only through its dedicated Unix frontdoor."""
from pathlib import Path
import re
import unittest

import yaml

REPO = Path(__file__).resolve().parents[3]


class ForgejoFrontdoorTests(unittest.TestCase):
    def test_forgejo_origin_and_socket(self):
        caddy = (REPO / "infra/caddy/Caddyfile.vps").read_text()
        block = re.search(
            r"(?ms)^https://forgejo\.commonthing\.net \{\n(.*?)^\}", caddy
        )
        self.assertIsNotNone(block)
        site = block.group(1)
        self.assertEqual(site.count("reverse_proxy"), 1)
        self.assertIn("reverse_proxy unix//run/forgejo-frontdoor/http.sock", site)
        self.assertIn("header_up -Forwarded", site)
        self.assertIn("header_up X-Forwarded-For {remote_host}", site)
        self.assertNotIn("import app_common", site)
        self.assertNotIn("import api_common", site)
        self.assertIn('respond "Forgejo unavailable" 503', site)

    def test_forgejo_mount_keeps_caddy_ingress_only(self):
        compose = yaml.safe_load(
            (REPO / "infra/compose/compose.vps.override.yml").read_text()
        )
        caddy = compose["services"]["caddy"]
        self.assertEqual(set(caddy["networks"]), {"ingress"})
        mounts = [
            v for v in caddy["volumes"]
            if isinstance(v, dict) and v.get("target") == "/run/forgejo-frontdoor"
        ]
        self.assertEqual(mounts, [{
            "type": "bind",
            "source": "/var/lib/forgejo-course/frontdoor",
            "target": "/run/forgejo-frontdoor",
            "read_only": True,
            "bind": {"create_host_path": False},
        }])
        self.assertTrue(all(
            "/run/forgejo-frontdoor" not in str(service.get("volumes", []))
            for name, service in compose["services"].items()
            if name != "caddy"
        ))
        self.assertNotIn("/var/lib/forgejo-course/data", str(caddy["volumes"]))
