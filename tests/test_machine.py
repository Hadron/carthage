# Copyright (C) 2026, Hadron Industries, Inc.
# Carthage is free software; you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License version 3
# as published by the Free Software Foundation. It is distributed
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the file
# LICENSE for details.
"""Path validation without starting an SSH connection."""
from types import SimpleNamespace
from typing import cast

import pytest

from carthage.machine import Machine, MachineCommandStream, _MachineDiagnosticSink, _stop_machine_transport_process


@pytest.mark.parametrize('path', [
    '', 'relative.sock', '/tmp/a:b', '/tmp/a\\b', '/tmp/[a]',
    '/tmp/a\nb', '/tmp/a\rb', '/tmp/a\x00b', '/' + 'a' * 108,
])
def test_invalid_target(path, loop):
    machine = SimpleNamespace(runas_user='root', ssh_login_user='root')

    async def check():
        async with Machine.socket_forward(cast(Machine, machine), path):
            pytest.fail('invalid path accepted')

    with pytest.raises(ValueError):
        loop.run_until_complete(check())


@pytest.mark.parametrize('name', ['a:b', 'a\\b', '[a]', 'a\nb', 'a\rb'])
def test_invalid_local_path(tmp_path, name, loop):
    directory = tmp_path / name
    directory.mkdir()
    machine = SimpleNamespace(
        runas_user='root', ssh_login_user='root',
        config_layout=SimpleNamespace(local_run_dir=str(directory)))

    async def check():
        async with Machine.socket_forward(cast(Machine, machine), '/tmp/target.sock'):
            pytest.fail('invalid local path accepted')

    with pytest.raises(ValueError):
        loop.run_until_complete(check())
    assert list(directory.iterdir()) == []


@pytest.mark.parametrize('command', ['', 'cat', b'cat', []])
def test_command_requires_argv(command):
    machine = SimpleNamespace(ssh_login_user='login')
    with pytest.raises(TypeError):
        Machine._ssh_command_args(cast(Machine, machine), command, 'login')


def test_command_user_and_arguments():
    machine = SimpleNamespace(ssh_login_user='login')
    argv = ['printf', '%s', 'literal ; $(false) spaces']
    assert Machine._ssh_command_args(cast(Machine, machine), argv, 'login') == argv
    with pytest.raises(ValueError):
        Machine._ssh_command_args(cast(Machine, machine), argv, 'other')


def test_diagnostic_callback_receives_bytes_and_stops_on_close():
    received = []
    sink = _MachineDiagnosticSink(received.append)
    assert sink.write(b'\xff\x00diagnostic') == 12
    sink.close()
    sink.write(b'after close')
    assert received == [b'\xff\x00diagnostic']


def test_command_stream_can_share_a_descriptor():
    stream = MachineCommandStream(5, 5)
    assert stream.read_fd == stream.write_fd == 5


def test_stop_process_tolerates_exit_during_signal(loop):
    class ExitingProcess:
        process = SimpleNamespace(is_alive=lambda: (True, None))
        reaped = False

        def terminate(self):
            raise ProcessLookupError('exited after is_alive')

        def __await__(self):
            async def reap():
                self.reaped = True
            return reap().__await__()

    process = ExitingProcess()
    loop.run_until_complete(_stop_machine_transport_process(process))
    assert process.reaped
