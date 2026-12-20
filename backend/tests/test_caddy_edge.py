"""Режим compose.caddy.yml: сеть caddy-docker-proxy общая с другими проектами.

Раньше nginx фронта и headscale стояли в этой сети без всякой проверки: соседний
контейнер ходил в панель мимо NODEROOST_ALLOW_IPS, подставлял X-Forwarded-For
(сам выбирал ключ лимита входа) и видел управляющий API headscale. Теперь в
сети только frontend, и он пускает лишь запросы с пропуском от Caddy.
"""

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SECRET = "${NODEROOST_EDGE_SECRET"


class _Loader(yaml.SafeLoader):
    """Теги compose (!reset, !override) - как обычные значения."""


_Loader.add_multi_constructor("!", lambda loader, tag, node: (
    loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
    else loader.construct_mapping(node) if isinstance(node, yaml.MappingNode)
    else loader.construct_scalar(node)))


def _compose(name):
    return yaml.load((ROOT / name).read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506


class CaddyComposeTest(unittest.TestCase):
    def setUp(self):
        self.caddy = _compose("compose.caddy.yml")["services"]

    def test_only_frontend_on_proxy_network(self):
        for name, svc in self.caddy.items():
            nets = (svc or {}).get("networks") or {}
            if "caddy" in nets:
                self.assertEqual(name, "frontend", f"{name} в общей сети прокси")

    def test_headscale_has_no_proxy_labels(self):
        hs = self.caddy.get("headscale") or {}
        self.assertFalse(hs.get("labels"))
        self.assertFalse(hs.get("networks"))

    def test_every_upstream_gets_the_pass(self):
        labels = self.caddy["frontend"]["labels"]
        proxies = [k for k in labels if k.endswith(".reverse_proxy")]
        self.assertTrue(proxies)
        for key in proxies:
            self.assertIn("{{upstreams", labels[key], key)
            up = labels.get(key + ".header_up", "")
            self.assertTrue(up.startswith("X-Noderoost-Edge " + SECRET), key)

    def test_secret_is_required(self):
        env = self.caddy["frontend"]["environment"]
        self.assertTrue(env["NODEROOST_EDGE_SECRET"].startswith(SECRET + ":?"))

    def test_hs_domain_hides_management_api(self):
        labels = self.caddy["frontend"]["labels"]
        hs = {k: v for k, v in labels.items() if k.startswith("caddy_1.")}
        blocked = {v for k, v in hs.items() if re.fullmatch(r"caddy_1\.handle_\d+", k)}
        self.assertIn("/api/v1*", blocked)
        self.assertIn("/swagger*", blocked)

    def test_base_and_tls_do_not_enable_the_check(self):
        # С compose.tls.yml свой Caddy пропуск не ставит: секрет во frontend
        # закрыл бы панель целиком.
        for name in ("compose.yml", "compose.tls.yml"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertNotIn("NODEROOST_EDGE_SECRET", text, name)


class NginxEdgeTest(unittest.TestCase):
    def setUp(self):
        self.conf = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
        self.public = (ROOT / "frontend" / "nginx-public.conf").read_text(encoding="utf-8")

    def test_every_server_checks_the_pass(self):
        servers = self.conf.split("\nserver {")[1:]
        self.assertEqual(len(servers), 2)
        for body in servers:
            self.assertIn('if ($noderoost_gate = "00")', body)
            self.assertIn("return 444;", body)

    def test_pass_is_not_forwarded_upstream(self):
        for text in (self.conf, self.public):
            self.assertEqual(text.count("proxy_pass "),
                             text.count('proxy_set_header X-Noderoost-Edge "";'))

    def test_hs_server_blocks_management_api(self):
        hs = self.conf.split("listen 8081;")[1]
        self.assertRegex(hs, r"location \^~ /api/v1 \{\s*return 404;")
        self.assertRegex(hs, r"location \^~ /swagger \{\s*return 404;")


if __name__ == "__main__":
    unittest.main()
