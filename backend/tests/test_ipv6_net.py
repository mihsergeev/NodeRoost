"""ops/ipv6-net.sh: IPv6 в сети контейнеров, чтобы панель видела адрес клиента.

Порты Caddy (compose.tls.yml) Docker публикует и на [::]. Пока у сети
контейнеров нет IPv6, соединение по IPv6 принимает docker-proxy на хосте и
открывает к Caddy новое от адреса шлюза сети. На живом сервере (Docker 29,
Compose 5.8.1) Caddy и backend видели 172.18.0.1 вместо клиента: с
private_ranges в NODEROOST_ALLOW_IPS панель открывалась любому IPv6-клиенту,
в аудит входа писался адрес шлюза, лимит агентов (60 в минуту на источник)
делился на всех IPv6-клиентов.

Сеть с IPv6 подключается отдельным compose.ipv6.yml, и только если Docker умеет
ее создать: на хосте, где фаервол затер цепочки ip6tables Docker, создание сети
падает, и `up -d` оставил бы панель лежать. Сеть пересоздает сам скрипт:
compose при смене enable_ipv6 запускал контейнеры со ссылкой на удаленную
сеть, backend не находил db.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "ops" / "ipv6-net.sh"

# Подставной docker: журнал вызовов и ответы из переменных окружения теста.
FAKE_DOCKER = r"""#!/bin/sh
echo "$*" >> "$TEST_DOCKER_LOG"
case "$1 $2" in
"compose config")
    if [ "$3" = --services ]; then
        for s in $TEST_SERVICES; do echo "$s"; done
    else
        echo "name: $TEST_PROJ"
        echo "services: {}"
    fi
    exit 0 ;;
"compose rm") exit 0 ;;
"network ls")
    [ "${TEST_NET_EXISTS:-0}" = 1 ] && echo "netid0123"
    exit 0 ;;
"network create")
    if [ "${TEST_PROBE_FAIL:-0}" = 1 ]; then
        echo "Error response from daemon: Failed to Setup IP tables: ip6tables: No chain/target/match by that name." >&2
        exit 1
    fi
    echo "probeid"
    exit 0 ;;
"network rm") exit 0 ;;
"network inspect")
    [ "${TEST_NET_EXISTS:-0}" = 1 ] || exit 1
    if [ "$3" = -f ]; then
        case "$4" in
        *EnableIPv6*) echo "${TEST_NET_V6:-false}" ;;
        *Containers*) printf '%b' "${TEST_NET_MEMBERS:-}" ;;
        esac
    fi
    exit 0 ;;
"ps -aq") printf '%b' "${TEST_PS:-}"; exit 0 ;;
esac
exit 0
"""

FAKE_IP = """#!/bin/sh
[ "${TEST_HOST_V6:-1}" = 1 ] && echo "    inet6 2001:db8::10/64 scope global"
exit 0
"""

SERVICES = "db headscale backend frontend caddy"
PS = "".join(f"id{s} {s}\\n" for s in SERVICES.split())
MEMBERS = "".join(f"id{s} proj-{s}-1\\n" for s in SERVICES.split())


@unittest.skipUnless(sys.platform == "linux" and shutil.which("bash"), "requires Linux bash")
class TestIpv6Net(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, body in (("docker", FAKE_DOCKER), ("ip", FAKE_IP)):
            path = bin_dir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        self.app = self.root / "app"
        (self.app / "ops").mkdir(parents=True)
        shutil.copy(HELPER, self.app / "ops" / "ipv6-net.sh")
        (self.app / "compose.yml").write_text("services: {}\n", encoding="utf-8")
        self.log = self.root / "docker.log"
        self.log.write_text("", encoding="utf-8")
        self.env = dict(
            os.environ,
            PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            TEST_DOCKER_LOG=str(self.log),
            TEST_PROJ="proj",
            TEST_SERVICES=SERVICES,
            TEST_PS=PS,
            TEST_NET_MEMBERS=MEMBERS,
        )
        self.env.pop("COMPOSE_FILE", None)
        self.env.pop("COMPOSE_PROJECT_NAME", None)

    def write_env(self, compose_file="compose.yml:compose.tls.yml", extra=""):
        (self.app / ".env").write_text(
            "NODEROOST_VERSION=0.28.0\n"
            f"COMPOSE_FILE={compose_file}\n"
            "NODEROOST_ALLOW_IPS=203.0.113.10 private_ranges\n" + extra,
            encoding="utf-8",
        )

    def compose_file(self):
        for line in (self.app / ".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("COMPOSE_FILE="):
                return line.split("=", 1)[1]
        return None

    def run_helper(self, *args, code=0, **env):
        result = subprocess.run(
            ["bash", str(self.app / "ops" / "ipv6-net.sh"), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result, self.log.read_text(encoding="utf-8").splitlines()

    def test_fresh_install_enables_ipv6_without_touching_containers(self):
        self.write_env()
        _, calls = self.run_helper()
        self.assertEqual(self.compose_file(), "compose.yml:compose.tls.yml:compose.ipv6.yml")
        self.assertTrue(any(c.startswith("network create --ipv6 ") for c in calls), calls)
        self.assertFalse(any(c.startswith("compose rm") for c in calls), calls)

    def test_existing_ipv4_network_is_recreated_by_the_script(self):
        # compose сам пересоздавал сеть и запускал контейнеры со ссылкой на
        # удаленную: скрипт удаляет контейнеры панели и сеть, up -d поднимет все.
        self.write_env()
        result, calls = self.run_helper(TEST_NET_EXISTS="1")
        self.assertEqual(self.compose_file(), "compose.yml:compose.tls.yml:compose.ipv6.yml")
        self.assertIn(f"compose rm -sf {SERVICES}", calls)
        self.assertIn("network rm netid0123", calls)
        self.assertLess(calls.index(f"compose rm -sf {SERVICES}"), calls.index("network rm netid0123"))
        self.assertFalse(any(c.startswith("compose down") for c in calls), calls)
        self.assertIn("netid0123", result.stdout)

    def test_probe_failure_keeps_ipv4_and_warns(self):
        # Сеть с IPv6 не создается (цепочки ip6tables затерты фаерволом хоста):
        # включать нельзя, иначе up -d не поднимет панель.
        self.write_env()
        result, calls = self.run_helper(TEST_NET_EXISTS="1", TEST_PROBE_FAIL="1")
        self.assertEqual(self.compose_file(), "compose.yml:compose.tls.yml")
        self.assertFalse(any(c.startswith("compose rm") or c.startswith("network rm netid") for c in calls), calls)
        self.assertIn("ip6tables", result.stderr)
        self.assertIn("private_ranges", result.stderr)

    def test_probe_failure_is_quiet_without_host_ipv6(self):
        self.write_env()
        result, _ = self.run_helper(TEST_PROBE_FAIL="1", TEST_HOST_V6="0")
        self.assertEqual(self.compose_file(), "compose.yml:compose.tls.yml")
        self.assertEqual(result.stderr, "")

    def test_foreign_container_blocks_the_switch(self):
        # Контейнер вне активных сервисов (неактивный профиль, чужой проект) не
        # дал бы удалить сеть - режим не меняем.
        self.write_env()
        members = MEMBERS + "idother proj-client-a-1\\n"
        ps = PS + "idother client-a\\n"
        result, calls = self.run_helper(TEST_NET_EXISTS="1", TEST_NET_MEMBERS=members, TEST_PS=ps)
        self.assertEqual(self.compose_file(), "compose.yml:compose.tls.yml")
        self.assertFalse(any(c.startswith("compose rm") or c.startswith("network rm netid") for c in calls), calls)
        self.assertIn("proj-client-a-1", result.stderr)

    def test_already_enabled_does_nothing(self):
        self.write_env("compose.yml:compose.tls.yml:compose.ipv6.yml")
        _, calls = self.run_helper(TEST_NET_EXISTS="1", TEST_NET_V6="true", TEST_PROBE_FAIL="1")
        self.assertEqual(self.compose_file(), "compose.yml:compose.tls.yml:compose.ipv6.yml")
        self.assertFalse(any(c.startswith("network create") for c in calls), calls)
        self.assertFalse(any(c.startswith("compose rm") for c in calls), calls)

    def test_opt_out_switches_back(self):
        self.write_env("compose.yml:compose.ipv6.yml:compose.tls.yml", "NODEROOST_IPV6=0\n")
        _, calls = self.run_helper(TEST_NET_EXISTS="1", TEST_NET_V6="true")
        self.assertEqual(self.compose_file(), "compose.yml:compose.tls.yml")
        self.assertIn(f"compose rm -sf {SERVICES}", calls)
        self.assertFalse(any(c.startswith("network create") for c in calls), calls)

    def test_compose_file_from_environment_is_left_alone(self):
        self.write_env()
        _, calls = self.run_helper(COMPOSE_FILE="compose.yml:compose.tls.yml:compose.stand.yml")
        self.assertEqual(self.compose_file(), "compose.yml:compose.tls.yml")
        self.assertEqual(calls, [])

    def test_english_messages_for_install(self):
        self.write_env()
        result, _ = self.run_helper("--en", TEST_PROBE_FAIL="1")
        self.assertIn("Docker cannot create an IPv6 network", result.stderr)

    def test_private_ranges_warned_even_when_ipv6_is_on(self):
        # Проба не ловит "ip6tables": false - сеть с IPv6 создается, а клиент по
        # IPv6 все равно приходит с адреса шлюза и проходит private_ranges.
        for net_v6, exists in (("false", "0"), ("true", "1")):
            with self.subTest(net_v6=net_v6):
                self.write_env("compose.yml:compose.tls.yml:compose.ipv6.yml")
                result, _ = self.run_helper(TEST_NET_EXISTS=exists, TEST_NET_V6=net_v6)
                self.assertIn("private_ranges", result.stderr)
                self.assertIn("ip6tables", result.stderr)
        (self.app / ".env").write_text(
            "COMPOSE_FILE=compose.yml:compose.tls.yml:compose.ipv6.yml\n"
            "NODEROOST_ALLOW_IPS=203.0.113.10 192.168.1.0/24\n", encoding="utf-8")
        result, _ = self.run_helper(TEST_NET_EXISTS="1", TEST_NET_V6="true")
        self.assertNotIn("private_ranges", result.stderr)


class TestIpv6Wiring(unittest.TestCase):
    def test_base_compose_does_not_set_enable_ipv6(self):
        # Любое значение enable_ipv6 в compose.yml (и false тоже) меняет хеш сети:
        # обычный `docker compose up -d` после git pull пересоздал бы ее сам и
        # оставил контейнеры со ссылкой на удаленную сеть.
        self.assertNotIn("enable_ipv6", (ROOT / "compose.yml").read_text(encoding="utf-8"))
        override = (ROOT / "compose.ipv6.yml").read_text(encoding="utf-8")
        self.assertIn("networks:\n  internal:\n    enable_ipv6: true\n", override)

    def test_scripts_switch_the_network_before_starting_the_stack(self):
        update = (ROOT / "ops" / "update.sh").read_text(encoding="utf-8")
        self.assertLess(update.index("bash ops/ipv6-net.sh"), update.index("docker compose up -d </dev/null"))
        install = (ROOT / "ops" / "install.sh").read_text(encoding="utf-8")
        self.assertLess(install.index("bash ops/ipv6-net.sh --en"), install.index('"${COMPOSE[@]}" up -d'))


if __name__ == "__main__":
    unittest.main()
