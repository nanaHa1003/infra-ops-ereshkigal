"""Contracts for Immich image coordination, CPU inference, and PostgreSQL storage."""

from pathlib import Path
import unittest

from jinja2 import Environment, StrictUndefined
import yaml


ROOT = Path(__file__).resolve().parents[1]


def read_yaml(path):
    return yaml.safe_load((ROOT / path).read_text())


def render_immich(context):
    source = (ROOT / "roles/immich/templates/immich.yml.j2").read_text()
    return yaml.safe_load(
        Environment(undefined=StrictUndefined).from_string(source).render(context)
    )


class ImmichUpgradeContract(unittest.TestCase):
    def test_server_and_machine_learning_images_share_the_target_release(self):
        defaults = read_yaml("roles/immich/defaults/main.yml")
        tags = []
        for variable in ("immich_server_image", "immich_ml_image"):
            image_name = defaults[variable].partition("@")[0].rsplit("/", 1)[-1]
            tags.append(image_name.partition(":")[2])
        # A digest-only reference does not expose a release tag. Digests for the
        # server and ML images identify different artifacts.
        if all(tags):
            self.assertEqual(*tags)

    def test_database_layout_and_cpu_inference_defaults(self):
        defaults = read_yaml("roles/immich/defaults/main.yml")
        self.assertEqual(defaults["immich_postgres_data_path"], "immich/postgres-pg18")
        self.assertEqual(defaults["immich_postgres_mount_path"], "/var/lib/postgresql")
        self.assertEqual(defaults["immich_ml_devices"], [])
        self.assertEqual(defaults["immich_ml_usb_bus"], "")
        self.assertNotIn("-openvino", defaults["immich_ml_image"])

    def test_postgres_template_uses_the_configured_image_and_live_volume_layout(self):
        defaults = read_yaml("roles/immich/defaults/main.yml")
        context = {
            **defaults,
            "storage_root": "/mnt/storage",
            "vault_secrets": {
                "immich": {
                    "db_database_name": "immich",
                    "db_username": "immich",
                    "db_password": "test-only",
                }
            },
        }
        context["immich_postgres_image"] = "registry.example.test/immich/postgres@sha256:" + "b" * 64
        database = render_immich(context)["services"]["database"]
        self.assertEqual(database["image"], context["immich_postgres_image"])
        self.assertEqual(
            database["volumes"],
            ["/mnt/storage/immich/postgres-pg18:/var/lib/postgresql:Z"],
        )

    def test_storage_permissions_cover_live_pg18_and_preserved_pg14_directories(self):
        variables = read_yaml("inventory/group_vars/homelab/vars.yml")
        permissions = {row["path"]: row for row in variables["storage_permissions"]}
        for path in ("immich/postgres", "immich/postgres-pg18"):
            self.assertEqual(permissions[path]["owner"], 999)
            self.assertEqual(permissions[path]["group"], 0)
            self.assertEqual(permissions[path]["mode"], "0700")

    def test_recovery_uses_snapshot_postgres_major_for_immich_mount_layout(self):
        layouts = {
            "PostgreSQL 17.6": "/var/lib/postgresql/data",
            "PostgreSQL 18.2": "/var/lib/postgresql",
        }
        for playbook in (
            "roles/recovery/tasks/prepare.yml",
            "roles/recovery/tasks/start-service.yml",
        ):
            tasks = read_yaml(playbook)
            immich_task = next(
                task for task in tasks
                if task.get("ansible.builtin.include_role", {}).get("name") == "immich"
            )
            self.assertEqual(immich_task["vars"]["immich_postgres_data_path"], "immich/postgres")
            mount = Environment(undefined=StrictUndefined).from_string(
                immich_task["vars"]["immich_postgres_mount_path"]
            )
            for version, expected in layouts.items():
                with self.subTest(playbook=playbook, version=version):
                    plan = {"model": {"sources": {"immich-db": {"version": version}}}}
                    self.assertEqual(mount.render(recovery_pinned_plan=plan), expected)


if __name__ == "__main__":
    unittest.main()
