"""Domain migration must retain old entry points and isolate ACME providers."""
from pathlib import Path
import unittest
from jinja2 import Environment, StrictUndefined

ROOT = Path(__file__).resolve().parents[1]


class ParallelDomains(unittest.TestCase):
    def render(self, **extra):
        context = {'domain': 'ereshkigal.dedyn.io',
                   'vault_secrets': {'desec': {'api_token': 'fake-desec-token'},
                                     'cloudflare': {'caddy_api_token': 'A' * 40}}}
        context.update(extra)
        return Environment(undefined=StrictUndefined).from_string(
            (ROOT / 'roles/proxy/templates/Caddyfile.j2').read_text()).render(**context)

    def test_new_domain_keeps_old_routes_and_uses_separate_tls(self):
        config = self.render(proxy_public_domain='ereshkigal.cc')
        for prefix in ('auth.', 'blog.', 'cook.', 'tube.', 'photo.'):
            for domain, tls in (('ereshkigal.dedyn.io', 'desec_tls'), ('ereshkigal.cc', 'public_tls')):
                host = prefix + domain
                site = config.split(f'{host} {{', 1)[1].split('\n}\n', 1)[0]
                self.assertIn(f'import {tls}', site, host)
        self.assertNotIn('\nereshkigal.dedyn.io {', config)
        self.assertIn('www.ereshkigal.cc {', config)
        self.assertNotIn('\nereshkigal.cc {', config)
        self.assertIn('dns cloudflare ' + 'A' * 40, config)
        self.assertNotIn('disable_tlsalpn_challenge', config)

    def test_public_windmill_route_uses_its_own_authentication(self):
        config = self.render(proxy_public_domain='ereshkigal.cc', enabled_services=['windmill'])
        site = config.split('auto.ereshkigal.cc {', 1)[1].split('\n}\n', 1)[0]
        self.assertIn('import public_tls', site)
        self.assertIn('reverse_proxy http://windmill-server:8000', site)
        self.assertNotIn('forward_auth', site)
        self.assertNotIn('respond', site)
        self.assertNotIn('auto.ereshkigal.dedyn.io', config)
        self.assertNotIn('auto.ereshkigal.cc', self.render(proxy_public_domain='ereshkigal.cc'))

    def test_unconfigured_public_domain_preserves_legacy_only(self):
        config = self.render(enabled_services=['gopeed'])
        self.assertNotIn('ereshkigal.cc', config)
        self.assertNotIn('import public_tls', config)

    def test_gopeed_uses_the_standalone_outpost_before_proxying_to_gopeed(self):
        config = self.render(proxy_public_domain='ereshkigal.cc', enabled_services=['gopeed'])
        self.assertIn('\ndown.ereshkigal.cc {\n', config)
        site = config.split('\ndown.ereshkigal.cc {\n', 1)[1].split('\n}\n', 1)[0]
        self.assertNotIn('down.ereshkigal.dedyn.io', config)
        self.assertIn('import public_tls', site)
        self.assertIn('route {', site)
        callback = site.index('reverse_proxy /outpost.goauthentik.io/* http://ak-outpost-gopeed-outpost:9000')
        forward_auth = site.index('forward_auth http://ak-outpost-gopeed-outpost:9000')
        upstream = site.index('reverse_proxy http://gopeed:9999')
        self.assertLess(callback, forward_auth)
        self.assertLess(forward_auth, upstream)
        self.assertIn('uri /outpost.goauthentik.io/auth/caddy', site[forward_auth:upstream])
        self.assertNotIn('down.ereshkigal.cc', self.render(proxy_public_domain='ereshkigal.cc', enabled_services=[]))


    def test_filebrowser_uses_public_tls_and_native_oidc(self):
        config = self.render(proxy_public_domain='ereshkigal.cc', enabled_services=['filebrowser'])
        site = config.split('files.ereshkigal.cc {', 1)[1].split('\n}\n', 1)[0]
        self.assertIn('import public_tls', site)
        self.assertIn('reverse_proxy http://filebrowser:8080', site)
        self.assertNotIn('forward_auth', site)
        self.assertNotIn('remote_ip', site)
        self.assertNotIn('files.ereshkigal.cc', self.render(proxy_public_domain='ereshkigal.cc'))


if __name__ == '__main__':
    unittest.main()
