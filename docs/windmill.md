# Windmill

Windmill Community Edition uses its own PostgreSQL 18 cluster. Caddy joins its
dedicated Docker network. PostgreSQL stays on an internal network, and the
isolated worker has a separate network for outbound access. The first deployment
runs one worker with PID namespace isolation.

## Deployment

Set `vault_secrets.windmill.postgres_password` to a randomly generated password
of at least 24 characters in the encrypted Ansible Vault.

On a new instance, first apply `site.yml` with `--tags windmill` to create the
network and start the stack before applying the Caddy route. On the Docker host,
find the server's address on the proxy network:

```bash
docker inspect --format '{{(index .NetworkSettings.Networks "windmill_proxy").IPAddress}}' windmill-windmill-server-1
```

From your workstation, run `ssh -N -L 8080:CONTAINER_IP:8000 SERVER` with that
address and the SSH target from inventory. At `http://localhost:8080`, replace
the default root login and set the Base URL to `https://auto.ereshkigal.cc`.

In Authentik, create a dedicated confidential OAuth2/OpenID provider for
Windmill, register the strict redirect URI
`https://auto.ereshkigal.cc/user/login_callback/authentik`, and restrict the
application to the intended users. In Windmill, enable the built-in Authentik
provider under Instance settings → Authentication → SSO. Enter the Client ID,
Client Secret and the Authentik base URL `https://auth.ereshkigal.cc`.
[Windmill Authentik setup](https://www.windmill.dev/docs/misc/setup_oauth/#authentik)

Apply the Windmill stack and its Caddy route:

```bash
ansible-playbook site.yml -i inventory/hosts.ini --tags proxy,windmill
```

At `https://auto.ereshkigal.cc`, check `/api/health/status`, sign in through
Authentik, and run a manual and scheduled job.

## Cluster backup and recovery

After PostgreSQL starts, set `windmill_backup_enabled: true` in inventory and
apply `backup.yml`. The Restic jobs capture a `windmill-cluster/cluster.sql`
export with `pg_dumpall`, including PostgreSQL roles and workspace databases.
The export contains sensitive data and belongs in the existing protected backup
repositories.

Restore the selected Restic snapshot to scratch storage and restore the cluster
dump to a disposable PostgreSQL 18 instance with isolated networking and no
production mounts. Initialize with a distinct temporary superuser and connect to
a spare maintenance database to avoid conflicting with database and role names
in the dump. From a shell with the restored dump and the isolated database
container available, run:

```bash
docker exec -i RESTORE_CONTAINER psql -X --set ON_ERROR_STOP=on \
  -U restore_admin -d restore_maintenance < cluster.sql
```

Verify the Windmill roles and restored databases before starting a
test instance and checking a representative workflow. Windmill cluster recovery
uses this procedure, independently of the application's `recover.yml` support.
[Windmill cluster backup and restore](https://www.windmill.dev/docs/advanced/self_host#back-up-and-restore)
