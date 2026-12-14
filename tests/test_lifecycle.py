"""Regression checks for the public deployment and security contracts."""

from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from ansible.plugins.filter.core import to_bool
from jinja2 import Environment, StrictUndefined
import yaml


ROOT = Path(__file__).resolve().parents[1]
# Cloudflare DDNS has a standalone lifecycle and no prepare/down entry points.
ACTIVE = tuple(
    service
    for service in yaml.safe_load((ROOT / "inventory/group_vars/homelab/vars.yml").read_text())["enabled_services"]
    if service != "cloudflare_ddns"
)


def read_yaml(path):
    resolved = ROOT / path
    data = yaml.safe_load(resolved.read_text())
    if isinstance(data, list) and "tasks" in resolved.parts:
        expanded = []
        for task in data:
            include = task.get("ansible.builtin.import_tasks")
            if include:
                expanded.extend(read_yaml(resolved.parent / include))
            else:
                expanded.append(task)
        return expanded
    return data


def render(value, context):
    env = Environment(undefined=StrictUndefined)
    env.filters["bool"] = to_bool
    env.filters["to_json"] = json.dumps
    return env.from_string(str(value)).render(context)


class LifecycleContracts(unittest.TestCase):
    def test_prepare_never_starts_containers_or_schedules_ddns(self):
        for role in ACTIVE:
            path = ROOT / f"roles/{role}/tasks/prepare.yml"
            self.assertTrue(path.exists(), f"{role}: missing prepare entry")
            tasks = yaml.safe_load(path.read_text())
            for task in tasks:
                self.assertNotIn("community.docker.docker_compose_v2", task)
                self.assertNotIn("ansible.builtin.cron", task)
                self.assertNotIn("ansible.builtin.systemd", task)

    def test_normal_main_preserves_prepare_then_start_and_tags(self):
        for role in ACTIVE:
            tasks = yaml.safe_load((ROOT / f"roles/{role}/tasks/main.yml").read_text())
            self.assertEqual([task.get("ansible.builtin.import_tasks") for task in tasks],
                             ["prepare.yml", "start.yml"])

    def test_aria2_image_receives_the_vault_token_as_SECRET(self):
        context = read_yaml("roles/aria2/defaults/main.yml")
        context.update({"storage_root": "/mnt/storage", "timezone": "UTC",
                        "vault_secrets": {"aria2": {"rpc_secret": "test-token"}}})
        source = (ROOT / "roles/aria2/templates/aria2.yml.j2").read_text()
        service = yaml.safe_load(render(source, context))["services"]["aria2"]
        environment = dict(item.split("=", 1) for item in service["environment"])
        # superng6/aria2's run script passes SECRET as --rpc-secret.
        self.assertEqual(environment.get("SECRET"), "test-token")

    def test_aria2b_has_net_admin_and_read_only_kernel_modules(self):
        context = read_yaml("roles/aria2/defaults/main.yml")
        context.update({"storage_root": "/mnt/storage", "timezone": "UTC",
                        "vault_secrets": {"aria2": {"rpc_secret": "test-token"}}})
        source = (ROOT / "roles/aria2/templates/aria2.yml.j2").read_text()
        service = yaml.safe_load(render(source, context))["services"]["aria2"]
        self.assertEqual(service["cap_add"], ["NET_ADMIN"])
        self.assertIn("/lib/modules:/lib/modules:ro", service["volumes"])

    def test_gopeed_replaces_aria2_in_normal_deploy(self):
        services = read_yaml("inventory/group_vars/homelab/vars.yml")["enabled_services"]
        roles = {role["role"] for role in read_yaml("site.yml")[0]["roles"]}
        self.assertIn("gopeed", services)
        self.assertIn("gopeed", roles)
        self.assertNotIn("aria2", services)
        self.assertNotIn("aria2", roles)

    def test_gopeed_uses_shared_backend_without_publishing_a_host_port(self):
        context = read_yaml("roles/gopeed/defaults/main.yml")
        context.update({"storage_root": "/mnt/storage", "timezone": "UTC"})
        templates = ROOT / "roles/gopeed/templates"
        source = (templates / "gopeed.yml.j2").read_text()
        compose = yaml.safe_load(render(source, context))
        service = compose["services"]["gopeed"]
        self.assertNotIn("ports", service)
        self.assertEqual(service["networks"], ["backend"])
        self.assertEqual(compose["networks"]["backend"], {"name": "homelab_backend", "external": True})
        self.assertNotIn("command", service)
        self.assertFalse(any(key.startswith("GOPEED_") for key in service["environment"]))
        self.assertIn("/mnt/storage/gopeed/downloads:/app/Downloads:Z", service["volumes"])
        self.assertIn("/mnt/storage/gopeed/storage:/app/storage:Z", service["volumes"])
        config = json.loads((ROOT / "roles/gopeed/files/config.json").read_text())
        self.assertNotIn("username", config)
        self.assertNotIn("password", config)
        self.assertEqual(config["apiToken"], "")
        self.assertEqual(config["whiteDownloadDirs"], [config["downloadConfig"]["downloadDir"]])

    def test_filebrowser_shares_only_gopeed_downloads_and_scopes_personal_files(self):
        context = read_yaml("roles/gopeed/defaults/main.yml") | read_yaml("roles/filebrowser/defaults/main.yml")
        context.update({
            "storage_root": "/mnt/storage",
            "timezone": "UTC",
            "proxy_public_domain": "example.test",
            "enabled_services": ["gopeed", "filebrowser"],
            "proxy_caddy_ipv4_address": "172.23.0.14",
            "filebrowser_proxy_subnets": ["172.31.19.0/24", "fd00:42::/64"],
            "vault_secrets": {"filebrowser": {"oidc_client_id": "client", "oidc_client_secret": "test$secret"}},
        })
        templates = ROOT / "roles/filebrowser/templates"
        compose = yaml.safe_load(render((templates / "filebrowser.yml.j2").read_text(), context))
        service = compose["services"]["filebrowser"]
        self.assertNotIn("ports", service)
        self.assertEqual(service["environment"]["FILEBROWSER_OIDC_CLIENT_SECRET"], "test$$secret")
        self.assertEqual(service["networks"], ["filebrowser_proxy"])
        self.assertEqual(compose["networks"]["filebrowser_proxy"], {"name": "filebrowser_proxy", "external": True})
        proxy_template = ROOT / "roles/proxy/templates/proxy.yml.j2"
        proxy = yaml.safe_load(render(proxy_template.read_text(), {
            **context, "stack_root": "/opt/stack", "proxy_caddy_image": "example/caddy:test",
        }))
        self.assertEqual(proxy["services"]["caddy"]["networks"]["filebrowser_proxy"], {})
        self.assertEqual(proxy["networks"]["filebrowser_proxy"], compose["networks"]["filebrowser_proxy"])
        shared_path = "/mnt/storage/gopeed/downloads"
        self.assertEqual(
            [volume for volume in service["volumes"] if "/gopeed/" in volume],
            [f"{shared_path}:/srv/downloads:z"],
        )
        gopeed_template = ROOT / "roles/gopeed/templates/gopeed.yml.j2"
        gopeed = yaml.safe_load(render(gopeed_template.read_text(), context))["services"]["gopeed"]
        self.assertIn(f"{shared_path}:/app/Downloads:z", gopeed["volumes"])

        context["filebrowser_oidc_issuer_url"] = render(context["filebrowser_oidc_issuer_url"], context)
        config = yaml.safe_load(render((templates / "config.yml.j2").read_text(), context))
        self.assertEqual(config["http"]["trustedProxies"], context["filebrowser_proxy_subnets"])
        self.assertIn(f"http://localhost:{config['http']['port']}/health", service["healthcheck"]["test"])
        sources = {source["name"]: source["config"] for source in config["server"]["sources"]}
        self.assertEqual(set(sources), {"My Files", "Gopeed Downloads"})
        self.assertTrue(sources["My Files"]["defaultEnabled"])
        self.assertTrue(sources["My Files"]["createUserDir"])
        self.assertTrue(sources["Gopeed Downloads"]["defaultEnabled"])
        self.assertFalse(sources["Gopeed Downloads"]["defaultPermissions"]["delete"])
        self.assertTrue(all(source["private"] for source in sources.values()))
        methods = config["auth"]["methods"]
        self.assertFalse(methods["password"]["enabled"])
        self.assertEqual(methods["oidc"]["issuerUrl"], "https://auth.example.test/application/o/filebrowser/")
        self.assertIn(methods["oidc"]["adminGroup"], methods["oidc"]["userGroups"])

    def test_caddy_attaches_to_the_outpost_network_with_or_without_a_fixed_ip(self):
        source = (ROOT / "roles/proxy/templates/proxy.yml.j2").read_text()
        context = read_yaml("roles/proxy/defaults/main.yml")
        context.update({"stack_root": "/opt/stack", "storage_root": "/mnt/storage",
                        "enabled_services": ["gopeed"], "proxy_public_domain": "ereshkigal.cc"})
        for address in ("", "172.24.0.10"):
            with self.subTest(address=address):
                compose = yaml.safe_load(render(source, {**context, "proxy_caddy_ipv4_address": address}))
                networks = compose["services"]["caddy"]["networks"]
                self.assertEqual(set(networks), {"backend", "gopeed_auth"})
                if address:
                    self.assertEqual(networks["backend"]["ipv4_address"], address)
                self.assertEqual(compose["networks"]["gopeed_auth"], {"name": "gopeed_auth", "external": True})
        disabled = yaml.safe_load(render(source, {**context, "enabled_services": []}))
        self.assertNotIn("gopeed_auth", disabled["networks"])

    def test_gopeed_reports_an_unreachable_outpost_or_stale_host_ports(self):
        tasks = read_yaml("roles/gopeed/tasks/start.yml")
        report = next((task for task in tasks if task["name"] == "Report Gopeed Outpost configuration drift"), None)
        self.assertIsNotNone(report)
        condition = "{{ " + report["when"][-1].strip() + " }}"
        for networks, bindings, running, expected in (
            ({"gopeed_auth": {}}, None, True, "False"),
            ({"bridge": {}}, {}, True, "True"),
            ({"gopeed_auth": {}}, {"9000/tcp": [{"HostPort": "9000"}]}, True, "True"),
            ({"gopeed_auth": {}}, {}, False, "True"),
        ):
            with self.subTest(networks=networks, bindings=bindings, running=running):
                container = {"State": {"Running": running}, "NetworkSettings": {"Networks": networks},
                             "HostConfig": {"PortBindings": bindings}}
                self.assertEqual(render(condition, {"gopeed_outpost": {"exists": True, "container": container}}), expected)
        self.assertEqual(render(condition, {"gopeed_outpost": {"exists": False, "container": None}}), "True")

    def normalize_proxy_task(self, parameters):
        with tempfile.TemporaryDirectory(prefix="homelab-proxy-") as directory:
            context = read_yaml("roles/proxy/defaults/main.yml")
            context.update({"stack_root": directory, "storage_root": "/mnt/storage", "timezone": "UTC"})
            for source, target in (("proxy.yml.j2", "proxy"), ("docker-socket.yml.j2", "docker-proxy")):
                destination = Path(directory) / target / "docker-compose.yml"
                destination.parent.mkdir()
                destination.write_text(render((ROOT / "roles/proxy/templates" / source).read_text(), context))
            project = render(parameters["project_src"], context)
            files = parameters.get("files", ["docker-compose.yml"])
            if isinstance(files, str):
                files = yaml.safe_load(render(files, {**context,
                    "proxy_caddy_compose_file": {"stat": {"exists": True}},
                    "proxy_socket_compose_file": {"stat": {"exists": True}},
                }))
            standalone = shutil.which("docker-compose")
            command = [standalone] if standalone else ["docker", "compose"]
            command += ["--project-name", parameters.get("project_name", "proxy")]
            for file in files:
                command += ["-f", str(Path(project) / render(file, context))]
            result = subprocess.run(command + ["config", "--format", "json"], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

    def test_proxy_operations_use_the_complete_existing_project(self):
        for file in ("main.yml", "down.yml"):
            for task in read_yaml(f"roles/proxy/tasks/{file}"):
                parameters = task.get("community.docker.docker_compose_v2")
                if parameters:
                    with self.subTest(file=file, task=task["name"]):
                        model = self.normalize_proxy_task(parameters)
                        self.assertEqual(set(model["services"]), {"caddy", "docker-ro", "docker-rw"})

    def test_proxy_shared_networks_are_external(self):
        for task in read_yaml("roles/proxy/tasks/main.yml"):
            parameters = task.get("community.docker.docker_compose_v2")
            if parameters:
                model = self.normalize_proxy_task(parameters)
                for network in model["networks"].values():
                    with self.subTest(task=task["name"], network=network["name"]):
                        self.assertTrue(network.get("external", False))

    def test_proxy_recreation_is_scoped_to_requested_services(self):
        expected = {
            "Start/Update Caddy reverse proxy": ["caddy"],
            "Start/Update Docker socket proxies": ["docker-ro", "docker-rw"],
        }
        for task in read_yaml("roles/proxy/tasks/main.yml"):
            parameters = task.get("community.docker.docker_compose_v2")
            if parameters:
                with self.subTest(task=task["name"]):
                    self.assertEqual(parameters.get("services"), expected[task["name"]])
                    self.assertIs(parameters.get("dependencies"), False)

    def render_immich(self, host_vars=None):
        context = read_yaml("roles/immich/defaults/main.yml")
        context.update({
            "storage_root": "/mnt/storage",
            "vault_secrets": read_yaml("inventory/group_vars/all/vault.ci.yml")["vault_secrets"],
        })
        context.update(host_vars or {})
        source = (ROOT / "roles/immich/templates/immich.yml.j2").read_text()
        return yaml.safe_load(render(source, context))["services"]["immich-machine-learning"]

    def test_current_host_uses_cpu_ml_without_hardware_access(self):
        ml = self.render_immich(read_yaml("inventory/host_vars/ereshkigal.netbird.cloud/vars.yml"))
        self.assertNotIn("-openvino", ml["image"])
        self.assertNotIn("devices", ml)
        self.assertNotIn("device_cgroup_rules", ml)
        self.assertEqual(ml["volumes"], ["model-cache:/cache"])

    def test_default_ml_compose_has_no_empty_hardware_mounts(self):
        ml = self.render_immich()
        self.assertNotIn("devices", ml)
        self.assertNotIn("device_cgroup_rules", ml)
        self.assertEqual(ml["volumes"], ["model-cache:/cache"])

    def test_explicit_hardware_overrides_still_render(self):
        ml = self.render_immich({
            "immich_ml_image": "ghcr.io/immich-app/immich-machine-learning:v2.7.5-openvino",
            "immich_ml_devices": ["/dev/dri:/dev/dri"],
            "immich_ml_usb_bus": "/dev/bus/usb",
        })
        self.assertEqual(ml["devices"], ["/dev/dri:/dev/dri"])
        self.assertIn("c 189:* rmw", ml["device_cgroup_rules"])
        self.assertIn("/dev/bus/usb:/dev/bus/usb", ml["volumes"])

    def test_named_model_cache_has_no_bind_options(self):
        ml = self.render_immich()
        compose = {
            "services": {"ml": ml},
            "networks": {"backend": {}},
            "volumes": {"model-cache": {}},
        }
        standalone = shutil.which("docker-compose")
        command = [standalone] if standalone else ["docker", "compose"]
        result = subprocess.run(
            command + ["--project-name", "homelab-test", "-f", "-", "config", "--format", "json"],
            input=yaml.safe_dump(compose), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        mount = next(v for v in json.loads(result.stdout)["services"]["ml"]["volumes"] if v["target"] == "/cache")
        self.assertEqual(mount["type"], "volume")
        self.assertEqual(mount["source"], "model-cache")
        self.assertNotIn("bind", mount)

    def test_unchanged_templates_still_reconcile_services(self):
        for role in ACTIVE:
            tasks = read_yaml(f"roles/{role}/tasks/main.yml")
            context = {task["register"]: {"changed": False} for task in tasks if "register" in task}
            context[f"{role}_force_restart"] = False
            for task in tasks:
                if "community.docker.docker_compose_v2" not in task:
                    continue
                with self.subTest(role=role, task=task["name"]):
                    condition = task.get("when", "true")
                    self.assertEqual(render("{{ (" + condition + ") | bool }}", context), "True")

    def test_force_restart_controls_recreation_including_string_false(self):
        for role in ACTIVE:
            tasks = read_yaml(f"roles/{role}/tasks/main.yml")
            defaults = read_yaml(f"roles/{role}/defaults/main.yml")
            for flag, expected in ((False, "auto"), ("false", "auto"), (True, "always"), ("true", "always")):
                context = {task["register"]: {"changed": False} for task in tasks if "register" in task}
                context[f"{role}_force_restart"] = render(defaults[f"{role}_force_restart"], {"force_restart": flag})
                for task in tasks:
                    if "community.docker.docker_compose_v2" in task:
                        with self.subTest(role=role, flag=flag):
                            config = task["community.docker.docker_compose_v2"]
                            self.assertEqual(render(config.get("recreate", "auto"), context), expected)

    def test_caddy_config_change_recreates_the_bound_file(self):
        tasks = read_yaml("roles/proxy/tasks/main.yml")
        task = next(task for task in tasks if task["name"] == "Start/Update Caddy reverse proxy")
        context = {"proxy_caddy_config": {"changed": True}, "proxy_force_restart": False}
        config = task["community.docker.docker_compose_v2"]
        self.assertEqual(render(config.get("recreate", "auto"), context), "always")

    def test_caddy_start_does_not_require_a_prepare_result(self):
        tasks=read_yaml('roles/proxy/tasks/start.yml')
        config=next(task['community.docker.docker_compose_v2'] for task in tasks if task['name']=='Start/Update Caddy reverse proxy')
        self.assertEqual(render(config['recreate'],{'proxy_force_restart':False}),'auto')

    def test_rendered_secrets_are_private_and_excluded_from_diffs(self):
        for path in (ROOT / "roles").glob("*/tasks/main.yml"):
            for task in read_yaml(path):
                template = task.get("ansible.builtin.template")
                if not template:
                    continue
                for item in task.get("loop", [None]):
                    source = path.parent.parent / "templates" / render(template["src"], {"item": item})
                    if "vault_secrets" not in source.read_text():
                        continue
                    with self.subTest(role=path.parent.parent.name, source=source.name):
                        self.assertEqual(int(template["mode"], 8) & 0o077, 0)
                        self.assertIs(task.get("diff"), False)

    def test_shared_paths_have_shared_labels_and_proxy_is_read_only(self):
        context = {"stack_root": "/opt/stack", "storage_root": "/mnt/storage", "proxy_caddy_image": "caddy:test"}
        doc = yaml.safe_load(render((ROOT / "roles/proxy/templates/proxy.yml.j2").read_text(), context))
        mount = next(v for v in doc["services"]["caddy"]["volumes"] if "/apps/wordpress:" in v)
        self.assertEqual(set(mount.rsplit(":", 1)[1].split(",")), {"ro", "z"})

    def test_role_tags_are_available_for_every_active_service(self):
        play = read_yaml("site.yml")[0]
        tagged = {role["role"]: role.get("tags", []) for role in play["roles"] if isinstance(role, dict)}
        for role in ACTIVE:
            with self.subTest(role=role):
                self.assertIn(role, tagged.get(role, []))


class AnsibleSelection(unittest.TestCase):
    """Exercise selection through Ansible itself, with a local dummy inventory."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="homelab-selection-")
        self.addCleanup(self.temp.cleanup)
        self.scratch = Path(self.temp.name)
        self.inventory = self.scratch / "hosts.ini"
        self.inventory.write_text("[homelab]\nlocalhost ansible_connection=local\n")
        self.config = self.scratch / "ansible.cfg"
        self.config.write_text(
            f"[defaults]\nroles_path={ROOT / 'roles'}\n"
            f"local_tmp={self.scratch / 'local-tmp'}\n"
            f"remote_tmp={self.scratch / 'remote-tmp'}\n"
            "[privilege_escalation]\nbecome_ask_pass=false\n"
        )

    def run_playbook(self, playbook, *args, enabled=None):
        executable = shutil.which("ansible-playbook") or str(Path(sys.executable).parent / "ansible-playbook")
        env = dict(os.environ, ANSIBLE_CONFIG=str(self.config), ANSIBLE_NOCOLOR="1")
        env.pop("ANSIBLE_VAULT_PASSWORD_FILE", None)
        variables = {
            "ansible_become": False,
            "ansible_python_interpreter": sys.executable,
            "stack_root": str(self.scratch / "stacks"),
            "enabled_services": list(ACTIVE) if enabled is None else enabled,
        }
        return subprocess.run(
            [executable, str(ROOT / playbook), "-i", str(self.inventory),
             "-e", json.dumps(variables), *args],
            env=env, cwd=self.scratch, capture_output=True, text=True, timeout=60,
        )

    def test_recovery_bootstrap_rejects_conflicting_podman_without_removal(self):
        validation = ROOT / "roles/common/tasks/validate_packages.yml"
        self.assertTrue(validation.exists(), "missing side-effect-free package validation")
        play = self.scratch / "conflict.yml"
        play.write_text(yaml.safe_dump([{"hosts": "all", "gather_facts": False,
            "vars": {"common_remove_conflicts": False,
                     "ansible_facts": {"packages": {"podman": [{}]}}},
            "tasks": [{"ansible.builtin.import_tasks": str(validation)}]}]))
        result = self.run_playbook(str(play))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Conflicting container packages", result.stdout)
        self.assertRegex(result.stdout, r"changed=0\s")

    def test_tagged_deploy_selects_the_service_without_other_stacks(self):
        result = self.run_playbook("site.yml", "--list-tasks", "--tags", "homepage")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Start/Update Homepage", result.stdout)
        self.assertNotIn("Start/Update Caddy", result.stdout)
        self.assertNotIn("Start/Update Authentik", result.stdout)

    def test_teardown_never_selects_deployment_tasks(self):
        result = self.run_playbook("down.yml", "--list-tasks")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Shut down Mealie", result.stdout)
        self.assertNotIn("Start/Update", result.stdout)
        self.assertNotIn("Deploy ", result.stdout)

    def test_disabled_service_is_skipped_even_when_tagged(self):
        result = self.run_playbook("site.yml", "--check", "--tags", "homepage", enabled=[])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("skipping: [localhost]", result.stdout)
        self.assertRegex(result.stdout, r"changed=0\s")
        self.assertFalse((self.scratch / "stacks").exists())


if __name__ == "__main__":
    unittest.main()
