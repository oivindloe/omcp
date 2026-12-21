# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
from olib.py.cli.run.templates.py_ import PyRoot
from olib.py.cli.run.templates.roots import SubmoduleRoots, roots


@roots(
    [
        PyRoot(
            '.',
            noValidate=[
                'omcp/servers/**',
                'omcp/auth_proxy/**',
            ],
        ),
        SubmoduleRoots('olib'),
    ],
)
class Config:
    displayName = 'omcp'
    license = 'apache'
    public = True
    githubTestRunner = 'ol-base-oivindloe-light'
