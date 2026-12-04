# Copyright (C) 2026, Hadron Industries, Inc.
# Carthage is free software; you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License version 3
# as published by the Free Software Foundation. It is distributed
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the file
# LICENSE for details.
"""Path validation without starting an SSH connection."""
import asyncio
from types import SimpleNamespace
from typing import cast

import pytest

from carthage.machine import Machine


@pytest.mark.parametrize('path', [
    '', 'relative.sock', '/tmp/a:b', '/tmp/a\\b', '/tmp/[a]',
    '/tmp/a\nb', '/tmp/a\rb', '/tmp/a\x00b', '/' + 'a' * 108,
])
def test_invalid_target(path):
    machine = SimpleNamespace(runas_user='root', ssh_login_user='root')

    async def check():
        async with Machine.socket_forward(cast(Machine, machine), path):
            pytest.fail('invalid path accepted')

    with pytest.raises(ValueError):
        asyncio.run(check())


@pytest.mark.parametrize('name', ['a:b', 'a\\b', '[a]', 'a\nb', 'a\rb'])
def test_invalid_local_path(tmp_path, name):
    directory = tmp_path / name
    directory.mkdir()
    machine = SimpleNamespace(
        runas_user='root', ssh_login_user='root',
        config_layout=SimpleNamespace(local_run_dir=str(directory)))

    async def check():
        async with Machine.socket_forward(cast(Machine, machine), '/tmp/target.sock'):
            pytest.fail('invalid local path accepted')

    with pytest.raises(ValueError):
        asyncio.run(check())
    assert list(directory.iterdir()) == []
