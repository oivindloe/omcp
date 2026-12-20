# Copyright 2026 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~

"""Tests for GitHub Actions CI workflow wiring (not README prose)."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def test_ci_workflow_runs_pytest_and_checks_on_ubuntu_latest() -> None:
    """CI must run on ubuntu-latest with pytest and both repository checks."""
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "ubuntu-latest" in text
    assert "uv run pytest" in text
    assert "scripts/check_license.py" in text
    assert "scripts/check_cleanliness.py" in text


def test_ci_workflow_does_not_use_private_runner_or_olib_token() -> None:
    """CI must stay on GitHub-hosted runners without olib checkout secrets."""
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "OLIB_CHECKOUT_TOKEN" not in text
    assert "self-hosted" not in text
    assert "olib" not in text
