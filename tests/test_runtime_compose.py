# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for runtime compose generation, private env files, and kubeconfig symlinks."""

import os
import stat
import tempfile
import time
from pathlib import Path

from django.test import tag

from olib.py.django.test.cases import OTestCase
from omcp.auth.formats import HostedToken, dump_hosted_token
from omcp.auth.store import write_secret_file
from omcp.catalog import ServerInstance, load_catalog_text
from omcp.paths import state_home
from omcp.runtime.compose import render_base, render_instance
from omcp.runtime.enable import enable_selected
from omcp.runtime.errors import RuntimePlanError
from omcp.runtime.package import servers_root
from omcp.runtime.plan import write_compose_plan
from tests import django_setup

django_setup.configure_django()

_PROBE_YAML = """\
servers:
  probe:
    type: probe
    port: 9298
profiles:
  default:
    - probe
"""


def _instance(yaml_text: str, name: str) -> ServerInstance:
    """Load one catalog instance by id from a small YAML fixture."""
    catalog = load_catalog_text(yaml_text)
    return catalog.servers[name]


@tag('omcp')
class TestRuntimeCompose(OTestCase):
    """``write_compose_plan`` emits fragments and secrets under the state home."""

    isolated_home: Path
    config_home: Path

    def setUp(self) -> None:
        super().setUp()
        tmp_home = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(tmp_home.cleanup)
        self.isolated_home = Path(tmp_home.name)
        self.config_home = self.isolated_home / 'omcp-config'
        self._saved_environ = os.environ.copy()
        os.environ['HOME'] = str(self.isolated_home)
        os.environ.pop('XDG_CONFIG_HOME', None)
        os.environ.pop('XDG_STATE_HOME', None)
        os.environ.pop('OMCP_HOST_UID', None)
        os.environ.pop('OMCP_HOST_GID', None)

        def _restore_environ() -> None:
            os.environ.clear()
            os.environ.update(self._saved_environ)

        self.addCleanup(_restore_environ)

    def _enabled_from_yaml(self, yaml_text: str) -> tuple[ServerInstance, ...]:
        """Return instances enabled by ``enable_selected`` for the default profile."""
        catalog = load_catalog_text(yaml_text)
        servers = [catalog.servers[name] for name in catalog.profiles['default']]
        result = enable_selected(
            servers,
            config_home=self.config_home,
            home=self.isolated_home,
            refresh_hosted=False,
        )
        return result.enabled

    def test_generic_probe_fragment_publishes_localhost_9298(self) -> None:
        """Probe publishes catalog localhost port and uses the packaged servers tree."""
        probe = _instance(_PROBE_YAML, 'probe')
        base = render_base()
        fragment = render_instance(
            probe,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        self.assertEqual(base, 'name: omcp\n')
        self.assertIn('127.0.0.1:9298', fragment)
        self.assertIn(str(servers_root()), fragment)
        self.assertIn('MCP_HTTP_PORT', fragment)
        self.assertIn('9298', fragment)

    def test_generated_compose_lives_under_state_home(self) -> None:
        """Generated compose files live under XDG state, not the legacy MCP home."""
        enabled = self._enabled_from_yaml(_PROBE_YAML)
        plan = write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        self.assertTrue((plan.generated_dir / 'base.yml').is_file())
        self.assertTrue((plan.generated_dir / 'probe.yml').is_file())
        legacy_mcp_home = self.isolated_home / ('.' + 'mcp')
        self.assertFalse(legacy_mcp_home.exists())

    def test_token_file_instance_writes_private_runtime_env(self) -> None:
        """Grafana tokens land in a mode-0600 runtime env file, not compose YAML."""
        cred = self.config_home / 'credentials' / 'grafana'
        write_secret_file(cred, 'grafana-fixture-token\n')
        yaml_text = """\
servers:
  grafana:
    type: grafana
    port: 9190
    url: https://example.test
profiles:
  default:
    - grafana
"""
        enabled = self._enabled_from_yaml(yaml_text)
        plan = write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        self.assertTrue(plan.env_file.is_file())
        mode = plan.env_file.stat().st_mode
        self.assertEqual(mode & stat.S_IFREG, stat.S_IFREG)
        self.assertEqual(mode & 0o777, 0o600)
        text = plan.env_file.read_text(encoding='utf-8')
        self.assertIn('OMCP_GRAFANA_SERVICE_ACCOUNT_TOKEN', text)
        fragment = (plan.generated_dir / 'grafana.yml').read_text(encoding='utf-8')
        self.assertNotIn('grafana-fixture-token', fragment)

    def test_static_token_proxy_interpolates_auth_env_without_secrets_in_yaml(self) -> None:
        """Static proxies map auth header env keys through Compose interpolation only."""
        cred = self.config_home / 'credentials' / 'glitchtip'
        write_secret_file(cred, 'ignored-line\nglitchtip-fixture-token\n')
        yaml_text = """\
servers:
  glitchtip:
    type: glitchtip
    port: 9210
    url: https://glitchtip.example.test/mcp
profiles:
  default:
    - glitchtip
"""
        enabled = self._enabled_from_yaml(yaml_text)
        plan = write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        fragment = (plan.generated_dir / 'glitchtip.yml').read_text(encoding='utf-8')
        self.assertIn('GLITCHTIP_AUTH_HEADER_NAME: ${GLITCHTIP_AUTH_HEADER_NAME}', fragment)
        self.assertIn('GLITCHTIP_AUTH_HEADER_VALUE: ${GLITCHTIP_AUTH_HEADER_VALUE}', fragment)
        self.assertIn('GLITCHTIP_EXTRA_HEADERS: ${GLITCHTIP_EXTRA_HEADERS}', fragment)
        self.assertNotIn('glitchtip-fixture-token', fragment)
        env_text = plan.env_file.read_text(encoding='utf-8')
        self.assertIn('Bearer glitchtip-fixture-token', env_text)

    def test_two_grafana_instances_receive_distinct_env_keys(self) -> None:
        """Two Grafana rows receive distinct ``OMCP_*`` prefix keys in ``.env``."""
        for name, token in (('grafana', 'tok-a'), ('grafana-dev', 'tok-b')):
            write_secret_file(self.config_home / 'credentials' / name, f'{token}\n')
        yaml_text = """\
servers:
  grafana:
    type: grafana
    port: 9190
    url: https://grafana-a.test
  grafana-dev:
    type: grafana
    port: 9191
    url: https://grafana-b.test
profiles:
  default:
    - grafana
    - grafana-dev
"""
        enabled = self._enabled_from_yaml(yaml_text)
        plan = write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        env_text = plan.env_file.read_text(encoding='utf-8')
        self.assertIn('OMCP_GRAFANA_URL', env_text)
        self.assertIn('OMCP_GRAFANA_DEV_URL', env_text)
        self.assertNotEqual('OMCP_GRAFANA_URL', 'OMCP_GRAFANA_DEV_URL')

    def test_google_compose_mounts_resolved_credentials_path(self) -> None:
        """Gmail service-account compose mounts the resolved credentials file."""
        cred = self.config_home / 'credentials' / 'gmail'
        write_secret_file(cred, '{"type":"service_account"}\n')
        yaml_text = """\
servers:
  gmail:
    type: gmail
    port: 9193
    identity: service_account
profiles:
  default:
    - gmail
"""
        enabled = self._enabled_from_yaml(yaml_text)
        plan = write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        fragment = (plan.generated_dir / 'gmail.yml').read_text(encoding='utf-8')
        self.assertIn(str(cred), fragment)
        self.assertIn('/credentials/service-account.json', fragment)

    def test_hosted_oauth_compose_mounts_config_home_oauth(self) -> None:
        """Hosted Attio mounts the config oauth directory and names the token file."""
        oauth_dir = self.config_home / 'oauth'
        oauth_dir.mkdir(parents=True)
        token_path = oauth_dir / 'attio.json'
        write_secret_file(
            token_path,
            dump_hosted_token(
                HostedToken(
                    access_token='tokatt1',
                    refresh_token='rtfix01',
                    expires_at=int(time.time()) + 3600,
                ),
            ),
        )
        yaml_text = """\
servers:
  attio:
    type: attio
    port: 9200
profiles:
  default:
    - attio
"""
        enabled = self._enabled_from_yaml(yaml_text)
        plan = write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        fragment = (plan.generated_dir / 'attio.yml').read_text(encoding='utf-8')
        self.assertIn(f'{self.config_home / "oauth"}', fragment)
        self.assertIn('/oauth', fragment)
        self.assertIn('OAUTH_TOKEN_FILE: /oauth/attio.json', fragment)
        self.assertIn('MCP_ACCESS_TOKEN_ENV: ATTIO_ACCESS_TOKEN', fragment)

    def test_helm_omitted_allowed_contexts_leaves_allow_list_empty(self) -> None:
        """Helm without ``allowed_contexts`` sets an empty allow-list env value."""
        kube = self.isolated_home / '.kube'
        kube.mkdir(parents=True)
        (kube / 'config').write_text('apiVersion: v1\n', encoding='utf-8')
        yaml_text = """\
servers:
  helm:
    type: helm
    port: 9188
profiles:
  default:
    - helm
"""
        enabled = self._enabled_from_yaml(yaml_text)
        plan = write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        fragment = (plan.generated_dir / 'helm.yml').read_text(encoding='utf-8')
        self.assertIn('HELM_MCP_ALLOWED_CONTEXTS', fragment)
        self.assertIn('HELM_MCP_ALLOWED_CONTEXTS: ""', fragment)
        self.assertNotIn('dev,pub,kind-test', fragment)

    def test_kubernetes_fragment_pins_upstream_image_and_stays_read_only(self) -> None:
        """Kubernetes uses the pinned upstream image with read-only flags."""
        kube = self.isolated_home / '.kube'
        kube.mkdir(parents=True)
        (kube / 'config').write_text('apiVersion: v1\n', encoding='utf-8')
        yaml_text = """\
servers:
  kubernetes:
    type: kubernetes
    port: 9299
profiles:
  default:
    - kubernetes
"""
        enabled = self._enabled_from_yaml(yaml_text)
        plan = write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        fragment = (plan.generated_dir / 'kubernetes.yml').read_text(encoding='utf-8')
        self.assertIn('ghcr.io/containers/kubernetes-mcp-server:v0.0.66', fragment)
        self.assertIn('--read-only', fragment)
        self.assertIn('--stateless', fragment)

    def test_kubeconfig_symlink_points_at_home_kube_config(self) -> None:
        """Kubernetes enables a kubeconfig symlink under the state home."""
        kube = self.isolated_home / '.kube'
        kube.mkdir(parents=True)
        kube_config = kube / 'config'
        kube_config.write_text('apiVersion: v1\n', encoding='utf-8')
        yaml_text = """\
servers:
  kubernetes:
    type: kubernetes
    port: 9299
profiles:
  default:
    - kubernetes
"""
        enabled = self._enabled_from_yaml(yaml_text)
        write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        link = state_home() / 'kubeconfig'
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), kube_config.resolve())

    def test_kubeconfig_symlink_to_different_target_is_replaced(self) -> None:
        """A stale kubeconfig symlink is replaced to point at ``$HOME/.kube/config``."""
        kube = self.isolated_home / '.kube'
        kube.mkdir(parents=True)
        kube_config = kube / 'config'
        kube_config.write_text('apiVersion: v1\n', encoding='utf-8')
        other_kube = self.isolated_home / 'other-kubeconfig'
        other_kube.write_text('apiVersion: v1\n', encoding='utf-8')
        state = state_home()
        state.mkdir(parents=True, exist_ok=True)
        stale_link = state / 'kubeconfig'
        stale_link.symlink_to(other_kube)
        yaml_text = """\
servers:
  kubernetes:
    type: kubernetes
    port: 9299
profiles:
  default:
    - kubernetes
"""
        enabled = self._enabled_from_yaml(yaml_text)
        write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state,
            home=self.isolated_home,
        )
        self.assertTrue(stale_link.is_symlink())
        self.assertEqual(stale_link.resolve(), kube_config.resolve())

    def test_kubeconfig_state_path_that_is_not_a_symlink_raises(self) -> None:
        """A regular file at the state kubeconfig path blocks planning."""
        kube = self.isolated_home / '.kube'
        kube.mkdir(parents=True)
        (kube / 'config').write_text('apiVersion: v1\n', encoding='utf-8')
        state = state_home()
        state.mkdir(parents=True, exist_ok=True)
        (state / 'kubeconfig').write_text('not a symlink\n', encoding='utf-8')
        yaml_text = """\
servers:
  kubernetes:
    type: kubernetes
    port: 9299
profiles:
  default:
    - kubernetes
"""
        enabled = self._enabled_from_yaml(yaml_text)
        with self.assertRaises(RuntimePlanError):
            write_compose_plan(
                enabled,
                config_home=self.config_home,
                state_home=state,
                home=self.isolated_home,
            )

    def test_all_skipped_selection_writes_base_file_only(self) -> None:
        """When every instance is skipped, only ``base.yml`` is written."""
        yaml_text = """\
servers:
  grafana:
    type: grafana
    port: 9190
    url: https://example.test
profiles:
  default:
    - grafana
"""
        enabled = self._enabled_from_yaml(yaml_text)
        self.assertEqual(enabled, ())
        plan = write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        self.assertTrue((plan.generated_dir / 'base.yml').is_file())
        self.assertFalse((plan.generated_dir / 'grafana.yml').exists())

    def test_compose_project_is_omcp(self) -> None:
        """Generated compose names project ``omcp``, not the legacy compose project."""
        enabled = self._enabled_from_yaml(_PROBE_YAML)
        plan = write_compose_plan(
            enabled,
            config_home=self.config_home,
            state_home=state_home(),
            home=self.isolated_home,
        )
        base_yml = (plan.generated_dir / 'base.yml').read_text(encoding='utf-8')
        combined = base_yml + (plan.generated_dir / 'probe.yml').read_text(encoding='utf-8')
        self.assertEqual(base_yml, 'name: omcp\n')
        self.assertNotIn('omcp-next', combined)
        legacy_compose_project = 'local' + '-mcp'
        self.assertNotIn(legacy_compose_project, combined)
