# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Installer tests and an opt-in Docker smoke test for the installed wheel."""

import json
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
from django.test import tag

from olib.py.django.test.cases import OTestCase
from tests import django_setup

django_setup.configure_django()

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / 'install.sh'


def _subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a subprocess environment without pytest ``PYTHONPATH`` leakage."""
    env = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
    if extra:
        env.update(extra)
    return env


def _python_via_uv(min_spec: str = '>=3.12') -> str:
    """Resolve a Python interpreter with uv, installing 3.12 when needed (like ``install.sh``)."""
    env = _subprocess_env()
    find = subprocess.run(
        ['uv', 'python', 'find', min_spec],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if find.returncode == 0:
        path = find.stdout.strip()
        if path:
            return path
    install = subprocess.run(
        ['uv', 'python', 'install', '3.12'],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if install.returncode != 0:
        raise AssertionError(install.stdout + install.stderr)
    find = subprocess.run(
        ['uv', 'python', 'find', min_spec],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if find.returncode != 0 or not find.stdout.strip():
        raise AssertionError(find.stdout + find.stderr)
    return find.stdout.strip()


@tag('omcp')
class TestInstallSh(OTestCase):
    """Static and guarded checks for ``install.sh`` without live installs."""

    def test_install_sh_rejects_freebsd_uname_without_curl(self) -> None:
        """FreeBSD uname exits before ``curl`` and does not install ``omcp``."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = tmp_path / 'bin'
            fake_bin.mkdir()
            curl_log = tmp_path / 'curl.log'
            uname_script = fake_bin / 'uname'
            uname_script.write_text('#!/bin/sh\necho FreeBSD\n', encoding='utf-8')
            uname_script.chmod(0o755)
            curl_script = fake_bin / 'curl'
            curl_script.write_text(
                '#!/bin/sh\necho "$@" >> "' + str(curl_log) + '"\nexit 0\n',
                encoding='utf-8',
            )
            curl_script.chmod(0o755)
            home = tmp_path / 'home'
            home.mkdir()
            env = _subprocess_env(
                {
                    'HOME': str(home),
                    'PATH': os.pathsep.join([str(fake_bin), '/usr/bin', '/bin']),
                },
            )
            completed = subprocess.run(
                ['bash', str(INSTALL_SH)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )
            self.assertNotEqual(completed.returncode, 0)
            if curl_log.is_file():
                self.assertEqual(curl_log.read_text(encoding='utf-8'), '')
            self.assertFalse((home / '.local' / 'bin' / 'omcp').exists())

    def test_install_sh_darwin_uname_reaches_archive_url(self) -> None:
        """Darwin uname reaches the GitHub archive download before failing."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = tmp_path / 'bin'
            fake_bin.mkdir()
            curl_log = tmp_path / 'curl.log'
            uname_script = fake_bin / 'uname'
            uname_script.write_text('#!/bin/sh\necho Darwin\n', encoding='utf-8')
            uname_script.chmod(0o755)
            uv_script = fake_bin / 'uv'
            uv_script.write_text(
                '#!/bin/sh\nif [ "$1" = "python" ] && [ "$2" = "find" ]; then exit 0; fi\nexit 1\n',
                encoding='utf-8',
            )
            uv_script.chmod(0o755)
            curl_script = fake_bin / 'curl'
            curl_script.write_text(
                '#!/bin/sh\necho "$@" >> "' + str(curl_log) + '"\nexit 1\n',
                encoding='utf-8',
            )
            curl_script.chmod(0o755)
            home = tmp_path / 'home'
            home.mkdir()
            env = _subprocess_env(
                {
                    'HOME': str(home),
                    'PATH': os.pathsep.join([str(fake_bin), '/usr/bin', '/bin']),
                },
            )
            main_archive = 'https://github.com/oivindloe/omcp/archive/refs/heads/main.tar.gz'
            revision = '12ab' * 10
            commit_archive = f'https://github.com/oivindloe/omcp/archive/{revision}.tar.gz'
            for args, archive_url in (
                ([], main_archive),
                ([revision], commit_archive),
                (['../main'], None),
            ):
                with self.subTest(args=args):
                    curl_log.unlink(missing_ok=True)
                    completed = subprocess.run(
                        ['bash', str(INSTALL_SH), *args],
                        cwd=REPO_ROOT,
                        capture_output=True,
                        text=True,
                        check=False,
                        env=env,
                    )
                    self.assertNotEqual(completed.returncode, 0)
                    if archive_url is None:
                        self.assertFalse(curl_log.exists())
                    else:
                        self.assertIn(archive_url, curl_log.read_text(encoding='utf-8'))

    def test_install_sh_accepts_linux_and_darwin_uname(self) -> None:
        """The installer allows Linux and Darwin via ``uname -s``."""
        text = INSTALL_SH.read_text(encoding='utf-8')
        self.assertIn('uname -s', text)
        self.assertIn('Linux', text)
        self.assertIn('Darwin', text)

    def test_install_sh_installs_from_omcp_main_archive(self) -> None:
        """The installer downloads the main source archive and uses uv tool install."""
        text = INSTALL_SH.read_text(encoding='utf-8')
        self.assertIn(
            'https://github.com/oivindloe/omcp/archive/refs/heads/main.tar.gz',
            text,
        )
        self.assertIn('tar', text)
        self.assertIn('uv tool install', text)
        self.assertNotIn('git+https://github.com/oivindloe/omcp.git', text)
        self.assertTrue('$HOME/.local/bin' in text or '${HOME}/.local/bin' in text)
        self.assertIn('.local/bin/omcp-next', text)
        self.assertIn('rm', text)

    def test_install_sh_removes_leftover_omcp_next_binary(self) -> None:
        """A successful install removes a leftover ``omcp-next`` shim from ``~/.local/bin``."""
        real_uv = shutil.which('uv')
        if real_uv is None:
            self.skipTest('uv is not on PATH')
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / 'home'
            local_bin = home / '.local' / 'bin'
            local_bin.mkdir(parents=True)
            legacy = local_bin / 'omcp-next'
            legacy.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            legacy.chmod(0o755)

            staging = tmp_path / 'staging'
            omcp_main = staging / 'omcp-main'
            omcp_main.mkdir(parents=True)
            archive_proc = subprocess.run(
                ['git', 'archive', '--format=tar', 'HEAD'],
                cwd=REPO_ROOT,
                capture_output=True,
                check=True,
            )
            subprocess.run(
                ['tar', '-x', '-C', str(omcp_main)],
                input=archive_proc.stdout,
                check=True,
            )
            prepared_archive = tmp_path / 'main.tar.gz'
            subprocess.run(
                ['tar', '-czf', str(prepared_archive), '-C', str(staging), 'omcp-main'],
                check=True,
            )

            fake_bin = tmp_path / 'bin'
            fake_bin.mkdir()
            uname = fake_bin / 'uname'
            uname.write_text('#!/bin/sh\necho Linux\n', encoding='utf-8')
            uname.chmod(0o755)
            curl = fake_bin / 'curl'
            curl.write_text(
                '#!/bin/sh\n'
                'out=""\n'
                'while [ "$#" -gt 0 ]; do\n'
                '  case "$1" in\n'
                '    -o) out="$2"; shift 2 ;;\n'
                '    -*) shift ;;\n'
                '    *) shift ;;\n'
                '  esac\n'
                'done\n'
                f'cp "{prepared_archive}" "$out"\n',
                encoding='utf-8',
            )
            curl.chmod(0o755)
            uv_wrapper = fake_bin / 'uv'
            uv_wrapper.write_text(
                f'#!/bin/bash\nset -euo pipefail\nREAL_UV="{real_uv}"\n'
                'if [[ "$1" == "python" && "$2" == "find" ]]; then\n'
                '  exec "$REAL_UV" python find "${@:3}"\n'
                'fi\n'
                'if [[ "$1" == "python" && "$2" == "install" ]]; then\n'
                '  exit 0\n'
                'fi\n'
                'if [[ "$1" == "tool" && "$2" == "install" ]]; then\n'
                '  exec "$REAL_UV" tool install "${@:3}"\n'
                'fi\n'
                'exec "$REAL_UV" "$@"\n',
                encoding='utf-8',
            )
            uv_wrapper.chmod(0o755)

            env = _subprocess_env(
                {
                    'HOME': str(home),
                    'PATH': os.pathsep.join(
                        [str(fake_bin), str(local_bin), '/usr/bin', '/bin'],
                    ),
                },
            )
            completed = subprocess.run(
                ['bash', str(INSTALL_SH)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )
            self.assertEqual(
                completed.returncode,
                0,
                msg=completed.stdout + completed.stderr,
            )
            self.assertTrue((local_bin / 'omcp').exists())
            self.assertFalse(legacy.exists())

    def test_shipped_omcp_package_compiles_on_python_3_12(self) -> None:
        """Shipped ``omcp`` sources must parse on Python 3.12 (``uv tool install`` default)."""
        py312 = _python_via_uv('==3.12')
        completed = subprocess.run(
            [py312, '-m', 'compileall', '-q', str(REPO_ROOT / 'omcp')],
            capture_output=True,
            text=True,
            check=False,
            env=_subprocess_env(),
        )
        self.assertEqual(completed.returncode, 0, msg=completed.stdout + completed.stderr)

    def test_container_modules_import_on_image_python_versions(self) -> None:
        """Exercise import-time annotation evaluation on the server and proxy interpreters."""
        docs_schema = 'from app.schema_types import DocumentTree; DocumentTree.model_json_schema()'
        # Match the SDK in the pinned proxy image. Its bridge imports the pre-rename HTTP client.
        proxy_dependencies = ('--with', 'mcp-proxy==0.12.0', '--with', 'mcp==1.27.1')
        imports = (
            ('3.12', 'omcp/servers/_shared', 'import async_jobs', ()),
            ('3.12', 'omcp/servers/_shared', 'import drive_media', ('--with', 'google-api-python-client')),
            ('3.12', 'omcp/servers/clickup', 'import app.client', ('--with', 'httpx')),
            ('3.12', 'omcp/servers/googledocs', docs_schema, ('--with', 'pydantic')),
            ('3.13', 'omcp/auth_proxy', 'import entrypoint', ()),
            ('3.13', 'omcp/auth_proxy', 'import tool_filter', proxy_dependencies),
        )
        # uv can download a managed runtime when the requested Python version is absent.
        for python_version, module_dir, statement, dependencies in imports:
            with self.subTest(python_version=python_version, statement=statement):
                completed = subprocess.run(
                    [
                        'uv',
                        'run',
                        '--isolated',
                        '--no-project',
                        '--python',
                        python_version,
                        *dependencies,
                        'python',
                        '-c',
                        statement,
                    ],
                    cwd=REPO_ROOT / module_dir,
                    capture_output=True,
                    text=True,
                    check=False,
                    env=_subprocess_env(),
                    timeout=120,
                )
                self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    def test_uv_tool_install_from_tree_without_olib_checkout(self) -> None:
        """uv tool install succeeds when the tree has only an empty olib directory."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            extract_dir = tmp_path / 'tree'
            extract_dir.mkdir()
            archive = subprocess.run(
                ['git', 'archive', '--format=tar', 'HEAD'],
                cwd=REPO_ROOT,
                capture_output=True,
                check=True,
            )
            subprocess.run(
                ['tar', '-x', '-C', str(extract_dir)],
                input=archive.stdout,
                check=True,
            )
            init_py = extract_dir / 'omcp' / '__init__.py'
            self.assertTrue(init_py.is_file())
            version_line = next(
                line for line in init_py.read_text(encoding='utf-8').splitlines() if '__version__' in line
            )
            archived_version = version_line.split('=', 1)[1].strip().strip("'\"")
            olib_dir = extract_dir / 'olib'
            olib_dir.mkdir(exist_ok=True)
            for child in olib_dir.iterdir():
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            tool_root = tmp_path / 'uv-tools'
            tool_bin = tmp_path / 'uv-bin'
            tool_bin.mkdir()
            env = _subprocess_env(
                {
                    'UV_TOOL_DIR': str(tool_root),
                    'UV_TOOL_BIN_DIR': str(tool_bin),
                },
            )
            install = subprocess.run(
                ['uv', 'tool', 'install', '--force', '--python', '>=3.12', str(extract_dir)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                install.returncode,
                0,
                msg=install.stdout + install.stderr,
            )
            omcp_bin = tool_bin / 'omcp'
            self.assertTrue(omcp_bin.exists())
            version = subprocess.run(
                [str(omcp_bin), '--version'],
                capture_output=True,
                text=True,
                check=False,
                env=_subprocess_env(),
            )
            self.assertEqual(version.returncode, 0, msg=version.stdout + version.stderr)
            self.assertEqual(version.stdout.strip(), f'omcp {archived_version}')
            installed_roots = list(tool_root.glob('omcp/lib/python*/site-packages/omcp'))
            self.assertEqual(len(installed_roots), 1)
            probe_dockerfile = installed_roots[0] / 'servers' / 'probe' / 'Dockerfile'
            self.assertTrue(probe_dockerfile.is_file())

            isolated_home = tmp_path / 'install-home'
            isolated_home.mkdir()
            init_env = {**env, 'HOME': str(isolated_home)}
            init_env.pop('XDG_CONFIG_HOME', None)
            init_env.pop('XDG_STATE_HOME', None)
            init_run = subprocess.run(
                [str(omcp_bin), 'init'],
                env=init_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(init_run.returncode, 0, msg=init_run.stdout + init_run.stderr)
            servers_yml = isolated_home / '.config' / 'omcp' / 'servers.yml'
            self.assertTrue(servers_yml.is_file())
            catalog_text = servers_yml.read_text(encoding='utf-8')
            self.assertIn('probe', catalog_text)
            self.assertIn('9298', catalog_text)

    def test_installed_probe_serves_mcp(self) -> None:
        """Build and start packaged probe under a unique Compose project."""
        if os.environ.get('OMCP_TEST_DOCKER') != '1':
            self.skipTest('set OMCP_TEST_DOCKER=1 to build and run the installed probe')

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bin_path = tmp_path / 'bin'
            config = tmp_path / 'config'
            state = tmp_path / 'state'
            config_home = config / 'omcp'
            config_home.mkdir(parents=True)
            env = _subprocess_env(
                {
                    'UV_TOOL_BIN_DIR': str(bin_path),
                    'UV_TOOL_DIR': str(tmp_path / 'uv-tools'),
                    'XDG_CONFIG_HOME': str(config),
                    'XDG_STATE_HOME': str(state),
                    'MCP_SERVERS': '',
                }
            )
            self._smoke_command(['uv', 'build', '--wheel', '--out-dir', tmp], env=env, cwd=REPO_ROOT)
            (wheel,) = tmp_path.glob('omcp-*.whl')
            self._smoke_command(['uv', 'tool', 'install', str(wheel)], env=env, cwd=tmp_path)

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(('127.0.0.1', 0))
                port = int(listener.getsockname()[1])
            (config_home / 'servers.yml').write_text(
                f'servers:\n  probe:\n    type: probe\n    port: {port}\nprofiles:\n  default: [probe]\n',
                encoding='utf-8',
            )
            # Render using the shipped CLI, then override the shared omcp project name
            # for commands that create or remove Docker resources.
            self._smoke_command([str(bin_path / 'omcp'), 'config'], env=env, cwd=tmp_path)
            generated = state / 'omcp' / 'generated'
            project = f'omcp-smoke-{secrets.token_hex(8)}'
            compose = [
                'docker',
                'compose',
                '-p',
                project,
                '-f',
                str(generated / 'base.yml'),
                '-f',
                str(generated / 'probe.yml'),
            ]
            try:
                self._smoke_command([*compose, 'up', '-d', '--build'], env=env, cwd=tmp_path)
                self._assert_probe_initializes(port)
            finally:
                self._smoke_command([*compose, 'down', '--rmi', 'local'], env=env, cwd=tmp_path)

    def _smoke_command(self, args: list[str], *, env: dict[str, str], cwd: Path) -> None:
        """Run one opt-in smoke test command with bounded runtime and useful failure output."""
        result = subprocess.run(
            args,
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)

    def _assert_probe_initializes(self, port: int) -> None:
        """Wait for the packaged server to respond to an MCP initialize request."""
        deadline = time.monotonic() + 20
        request = {
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'initialize',
            'params': {
                'protocolVersion': '2025-03-26',
                'capabilities': {},
                'clientInfo': {'name': 'omcp-install-test', 'version': '1'},
            },
        }
        with httpx.Client(timeout=2, trust_env=False) as client:
            while time.monotonic() < deadline:
                try:
                    response = client.post(
                        f'http://127.0.0.1:{port}/mcp',
                        headers={'Accept': 'application/json, text/event-stream'},
                        json=request,
                    )
                except httpx.TransportError:
                    time.sleep(0.25)
                    continue
                response.raise_for_status()
                if response.headers.get('content-type', '').startswith('text/event-stream'):
                    payload = next(
                        line.removeprefix('data: ') for line in response.text.splitlines() if line.startswith('data: ')
                    )
                    reply = json.loads(payload)
                else:
                    reply = response.json()
                self.assertEqual(reply['id'], request['id'])
                self.assertEqual(reply['result']['serverInfo']['name'], 'probe')
                return
        self.fail('probe did not accept an MCP initialize request within 20 seconds')
