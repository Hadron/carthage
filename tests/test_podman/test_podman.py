# Copyright (C)  2022, 2023, 2024, 2025, Hadron Industries, Inc.
# Carthage is free software; you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License version 3
# as published by the Free Software Foundation. It is distributed
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the file
# LICENSE for details.
import asyncio
import json
import os
import pytest
import shutil
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from carthage.podman import *
from carthage.oci import oci_container_image, OciExposedPort, OciMount
from carthage.ansible import *
from carthage.container import container_image
from carthage.modeling import *
from carthage.image import SshAuthorizedKeyCustomizations
from carthage.ssh import SshKey, SshMountFixup
from carthage import *
from carthage.pki import PkiCustomizations, PemBundleTrustStore, trust_roots_key
from carthage.become_privileged import BecomePrivilegedMixin
from carthage.machine import FilesystemCustomization
import carthage.sh
from carthage.pytest import *

@pytest.mark.parametrize('fail_probe', [False, True])
def test_remote_podman_service_lifecycle(monkeypatch, tmp_path, fail_probe, loop):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from carthage.podman import container_host as module

    async def exercise():
        events = []

        @asynccontextmanager
        async def socket_service(factory, *, user, stderr):
            assert factory(Path('/guest/service.sock')) == [
                'podman', 'system', 'service', '--timeout', '900',
                'unix:///guest/service.sock']
            assert user == 'poduser'
            stderr(b'diagnostic')
            events.append('enter')
            endpoint = tmp_path/'service.sock'
            endpoint.touch()
            try:
                yield endpoint
            finally:
                endpoint.unlink(missing_ok=True)
                events.append('exit')

        async def ready():
            pass

        async def probe(*args):
            assert args == (f'--url=unix://{tmp_path/"service.sock"}', 'info')
            if fail_probe:
                raise RuntimeError('probe failed')

        monkeypatch.setattr(module.sh, 'podman', probe)
        host = object.__new__(module.RemotePodmanHost)
        host.machine = SimpleNamespace(name='test', socket_service=socket_service,
                                       async_become_ready=ready, start_machine=ready)
        host.user = 'poduser'
        host._operation_lock = asyncio.Lock()
        host._service_stack = None
        host.local_socket = None
        if fail_probe:
            with pytest.raises(RuntimeError, match='probe failed'):
                await host.start_container_host()
        else:
            await asyncio.gather(host.start_container_host(), host.start_container_host())
            assert events == ['enter']
            await host.stop_container_host()
            await host.stop_container_host()
        assert events == ['enter', 'exit']
        assert host.local_socket is None
        assert host._service_stack is None

    loop.run_until_complete(exercise())


@pytest.mark.parametrize('user', ['root', 'poduser'])
@pytest.mark.parametrize('resource', ['container', 'volume'])
def test_remote_podman_filesystem_stream(monkeypatch, user, resource, loop):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from carthage.podman import container_host as module

    async def exercise():
        events = []
        prefix = ['podman', 'unshare'] if user != 'root' else []
        arguments = (resource, 'mount', 'name with spaces;literal')

        async def run_command(*args, _user):
            assert list(args) == [*prefix, 'podman', *arguments]
            assert _user == user
            return SimpleNamespace(stdout=b'/guest/storage/resource\n')

        @asynccontextmanager
        async def command_stream(command, *, user, stderr):
            assert user == host.user
            assert command[:len(prefix)] == prefix
            assert command[len(prefix):len(prefix)+2] == ['sh', '-c']
            assert 'podman "$@" >/dev/null || exit;' in command[len(prefix)+2]
            assert command[-3:] == list(arguments)
            events.append('stream enter')
            try:
                yield 'stream'
            finally:
                events.append('stream exit')

        @asynccontextmanager
        async def filesystem_from_stream(stream):
            assert stream == 'stream'
            events.append('mount enter')
            try:
                yield Path('/controller/mount')
            finally:
                events.append('mount exit')

        host = object.__new__(module.RemotePodmanHost)
        host.machine = SimpleNamespace(run_command=run_command, command_stream=command_stream)
        host.user = user
        async def start():
            pass
        host.start_container_host = start
        monkeypatch.setattr(module.carthage.machine, 'filesystem_from_stream',
                            filesystem_from_stream, raising=False)
        with pytest.raises(RuntimeError, match='caller failed'):
            async with host.filesystem_access(*arguments) as path:
                assert path == Path('/controller/mount/guest/storage/resource')
                raise RuntimeError('caller failed')
        assert events == ['stream enter', 'mount enter', 'mount exit', 'stream exit']

    loop.run_until_complete(exercise())


state_dir = Path(__file__).parent.joinpath("test_state")



@pytest.fixture(scope='session')
def enable_podman():
    import carthage.plugins
    base_injector(carthage.plugins.load_plugin, 'carthage.podman')

@pytest.fixture(scope='module')
def ssh_mount_fixup(loop):
    '''Resolve :class:`SshMountFixup` (registered on the base injector) so
    that, when running as the "root" of a rootless user namespace (for
    example under ``podman unshare``), the system ssh config is readable for
    the ssh-based tests.  It is a no-op outside such a namespace.  The mount,
    if any, is removed when the base injector shuts down.
    '''
    inj = base_injector.claim('ssh_mount_fixup')(AsyncInjector)
    fixup = loop.run_until_complete(
        inj.get_instance_async(InjectionKey(SshMountFixup, _ready=False)))
    yield fixup
    inj.close()

@pytest.fixture(scope='module')
def ainjector(enable_podman, container_host_fixture, loop, ssh_mount_fixup):
    ainjector = base_injector.claim('test_podman.py')(AsyncInjector)
    config = ainjector.injector(carthage.ConfigLayout)
    config.state_dir = state_dir
    config.cache_dir = str(state_dir/'cache')
    state_dir.mkdir(parents=True, exist_ok=True)
    ainjector.add_provider(podman_container_host, container_host_fixture)
    if issubclass(container_host_fixture, MachineModel):
        ainjector.add_provider(ssh_jump_host, injector_access(podman_container_host))
    elif container_host_fixture is LocalPodmanSocket:
        ainjector.add_provider(podman_sftp_server_mount)
    container_host_instance = loop.run_until_complete(ainjector.get_instance_async(InjectionKey(podman_container_host, _ready=False)))
    try:
        host_machine = loop.run_until_complete(container_host_instance.ainjector.get_instance_async(InjectionKey(Machine, _ready=False)))
    except KeyError:
        host_machine = None
    try:
        if host_machine:
            loop.run_until_complete(host_machine.deploy())
    except Exception as e:
        logger.exception('Error bringing container_host to ready:')
        try:
            logger.info('Deleting %s', host_machine)
            loop.run_until_complete(host_machine.delete())
            host_machine = None
        except Exception:
            logger.exception('Error deleting container_host')
        raise e
    yield ainjector
    if host_machine:
        logger.info('Deleting %s', host_machine)
        try:
            loop.run_until_complete(host_machine.ainjector(host_machine.delete))
        except Exception as e:
            logger.exception('error cleaning up container host')
        
    shutil.rmtree(state_dir, ignore_errors=True)
    ainjector.close()

@pytest.fixture()
def layout_fixture(ainjector):
    loop = ainjector.loop
    ainjector.replace_provider(podman_layout)
    layout = loop.run_until_complete(ainjector.get_instance_async(CarthageLayout))
    yield layout
    try: loop.run_until_complete(
            layout.podman_net.instantiated.delete(force=True))
    except Exception: pass

    
@inject(config=ConfigLayout)
def volume_access_image(config):
    return config.podman.volume_access_image

class podman_layout(CarthageLayout):
    layout_name = 'podman'

    add_provider(machine_implementation_key, dependency_quote(PodmanContainer))
    add_provider(oci_container_image, volume_access_image)
    #add_provider(ansible_log, "/tmp/ansible.log")

    oci_interactive = True

    @provides('podman_net')
    class podman_net(NetworkModel):
        v4_config = V4Config(
            network='10.66.0.0/24',
            pool=('10.66.0.5', '10.66.0.20'))

        instantiated = injector_access(carthage.podman.PodmanNetwork)

    @provides('metric_net')
    class metric_net(NetworkModel):
        v4_config = V4Config(
            network='10.67.0.0/24',
            metric=200)

        instantiated = injector_access(carthage.podman.PodmanNetwork)

    class FromScratchDebian(PodmanFromScratchImage):
        oci_image_cmd = 'bash'
        oci_image_tag = 'localhost/from_scratch_debian'

    class DebianWithAuthorizedKeys(PodmanImage):
        oci_image_tag = 'localhost/authorized-debian:latest'
        authorized_keys = image_layer_task(SshAuthorizedKeyCustomizations)

    class ImageModelCustomizations(PodmanImageModel):

        oci_image_tag = 'localhost/carthage_podman:image_model'

        class fs_cust(FilesystemCustomization):

            @setup_task("Test filesystem customization in image model")
            def test_fscust(self): pass

        class container_cust(ContainerCustomization):

            @setup_task("Test container customization")
            def test_container_cust(self): pass

    class foo(MachineModel):

        name = 'foo.com'

    class ssh_test(MachineModel):
        name = 'ssh-test.foo.com'
        ip_address = '127.0.0.1'
        podman_options = ('--privileged',)
        add_provider(OciExposedPort(22))

    class mount_test(MachineModel):
        add_provider(OciMount(
            mount_type='bind',
            destination='/host',
            source='/',
        ))

    class ansible_test(MachineModel):

        add_provider(trust_roots_key, when_needed(
            PemBundleTrustStore, 'root_certs',
            Path(__file__).parent.parent.joinpath('resources/cacerts.pem')))

        class cust(FilesystemCustomization):

            @setup_task("Install Ansible")
            async def install_ansible(self):
                await self.run_command('apt', 'update')
                await self.run_command('apt', '-y', 'install', 'ansible')

            pki_cust = PkiCustomizations
            do_roles = ansible_role_task(os.path.dirname(__file__) + "/../resources/test_ansible_role")

    class stamps_discarded(MachineModel):

        #A machine to confirm that stamps are ignored after a machine is deleted
        task_called = False
        class cust(FilesystemCustomization):

            @setup_task("Set variable")
            def set_variable(self):
                self.host.model.task_called = True

    @provides("true_image")
    class TrueImage(ContainerfileImageModel):

        oci_image_tag = 'localhost/true:latest'
        container_context = '../resources/true_container'
        build_args = {
            'contents': 'This is a string written into a file'
            }
        

    @provides("dynamic_image")
    class DynamicContainerFileImage(ContainerfileImage):
        oci_image_tag = 'localhost/dynamic:latest'
        container_context = '../resources/dynamic_container'

        @setup_task('Create dynamic script')
        def create_dynamic_script(self):
            self.output_path.joinpath('script').write_text('''\
#!/bin/sh
exit 0
            ''')


    class true_machine(MachineModel):
        add_provider(oci_container_image, injector_access("true_image"))

        name = 'true-machine'

    class dynamic_machine(MachineModel):
        add_provider(oci_container_image, injector_access("dynamic_image"))

        name = 'dynamic-machine'

    class pod_group(ModelGroup):
        add_provider(OciExposedPort(22))

        @provides(InjectionKey(PodmanPod))
        class pod(PodmanPod):
            name = 'carthage-test-pod'

        class pod_member(MachineModel):
            pass

    class networked_container(MachineModel):

        class config(NetworkConfigModel):
            add('eth0',
                mac=None,
                net=podman_net)


    class net_pod(PodmanPodModel):

        name = 'net_test'
        class config(NetworkConfigModel):
            add('eth0', mac=None, net=podman_net)

        class container(MachineModel):
            pass

    class volume(PodmanVolume):
        name = 'test_volume'


    class populated_volume(PodmanVolume):

        name = 'populated_volume'

        @setup_task("Write a file")
        async def write_file(self):
            async with self.filesystem_access() as path:
                p = path/"foo"
                p.write_text("some text goes here\n")

    class populated_volume_container(MachineModel):
        name = 'populated-volume-container'

        add_provider(OciMount(
            source=InjectionKey('populated_volume'),
            destination='/volume'))
        
@async_test
async def test_podman_create(ainjector):
    l = await ainjector(podman_layout)
    ainjector = l.ainjector
    machine = l.foo.machine
    await machine.async_become_ready()
    assert await machine.find()
    machine.stop_timeout = 1
    async with machine.machine_running(ssh_online=False):
        assert await machine.is_machine_running()
    await machine.delete()
    assert not await machine.find()


@async_test
async def test_container_exec(ainjector):
    l = await ainjector(podman_layout)
    ainjector = l.ainjector
    machine = l.foo.machine
    try:
        await machine.async_become_ready()
        machine.stop_timeout = 1
        async with machine.machine_running(ssh_online=False):
            assert 'root' in str(await machine.container_exec('ls'))
    finally:
        await machine.delete()

@async_test
async def test_run_command_cwd(ainjector):
    l = await ainjector(podman_layout)
    ainjector = l.ainjector
    machine = l.foo.machine
    try:
        await machine.async_become_ready()
        machine.stop_timeout = 1
        async with machine.machine_running(ssh_online=False):
            result = await machine.run_command('pwd', _cwd='/tmp')
            assert str(result.stdout, 'utf-8').strip() == '/tmp'
    finally:
        await machine.delete()

@async_test
async def test_container_exec_stdin(ainjector):
    l = await ainjector(podman_layout)
    ainjector = l.ainjector
    machine = l.foo.machine
    try:
        await machine.async_become_ready()
        machine.stop_timeout = 1
        async with machine.machine_running(ssh_online=False):
            r = await machine.container_exec('base64', _in='test', _bg=True)
            assert r.stdout == b'dGVzdA==\n'
    finally:
        await machine.delete()

@async_test
async def test_container_ssh(ainjector):
    l = await ainjector(podman_layout)
    ainjector = l.ainjector
    machine = l.ssh_test.machine
    await ainjector.get_instance_async(SshKey)
    try:
        await machine.async_become_ready()
        machine.stop_timeout = 1
        async with machine.machine_running(ssh_online=False):
            await machine.container_exec('apt', 'update')
            await machine.container_exec(
                'apt', '-y', '--no-install-recommends', 'install', 'openssh-server')
            await machine.apply_customization(SshAuthorizedKeyCustomizations)
            try:
                await machine.container_exec('mkdir', '/run/sshd')
            except carthage.sh.ErrorReturnCode:
                # may already exist
                pass
            await machine.container_exec('/usr/sbin/sshd')
            with TestTiming(400):
                await machine.ssh_online()
    finally:
        await machine.delete()


@async_test
async def test_socket_forward(ainjector, monkeypatch):
    class PrivilegedContainer(BecomePrivilegedMixin, PodmanContainer):
        pass

    class SocketLayout(podman_layout):
        class ssh_test(podman_layout.ssh_test):
            add_provider(machine_implementation_key, dependency_quote(PrivilegedContainer))

    l = await ainjector(SocketLayout)
    ainjector = l.ainjector
    machine = l.ssh_test.machine
    await ainjector.get_instance_async(SshKey)
    try:
        await machine.async_become_ready()
        machine.stop_timeout = 1
        async with machine.machine_running(ssh_online=False):
            await machine.container_exec('apt', 'update')
            await machine.container_exec(
                'apt', '-y', '--no-install-recommends', 'install',
                'openssh-server', 'socat', 'sudo', 'acl', 'procps')
            await machine.apply_customization(SshAuthorizedKeyCustomizations)
            try:
                await machine.container_exec('mkdir', '/run/sshd')
            except carthage.sh.ErrorReturnCode:
                # may already exist
                pass
            await machine.container_exec('/usr/sbin/sshd')
            with TestTiming(400):
                await machine.ssh_online()
            diagnostics = []
            async with machine.command_stream(
                    ['sh', '-c', 'printf stream-diagnostic >&2; exec cat'],
                    stderr=diagnostics.append) as stream:
                payload = bytes(range(256))
                os.write(stream.write_fd, payload)
                result = await asyncio.wait_for(
                    asyncio.to_thread(os.read, stream.read_fd, len(payload)), 10)
                assert result == payload
            assert b''.join(diagnostics) == b'stream-diagnostic'
            async with machine.command_stream(['id', '-un'], user='nobody') as stream:
                assert (await asyncio.to_thread(os.read, stream.read_fd, 128)).strip() == b'nobody'
            with pytest.raises(carthage.sh.ErrorReturnCode_7):
                async with machine.command_stream(['sh', '-c', 'exit 7']) as stream:
                    assert await asyncio.to_thread(os.read, stream.read_fd, 1) == b''
            async with machine.command_stream(
                    ['sh', '-c', 'printf ready; cat >/dev/null; touch /tmp/carthage-stream-eof'],
                    user='nobody') as stream:
                assert await asyncio.to_thread(os.read, stream.read_fd, 5) == b'ready'
            await machine.container_exec('test', '-f', '/tmp/carthage-stream-eof')
            from carthage.machine import filesystem_from_stream
            async with machine.command_stream(['/usr/lib/openssh/sftp-server']) as stream:
                async with filesystem_from_stream(stream) as root:
                    marker = root/'tmp'/'carthage-stream-marker'
                    marker.write_bytes(b'passive-sftp-\x00\xff')
                    assert marker.read_bytes() == b'passive-sftp-\x00\xff'
                    marker.unlink()
            await machine.container_exec('mkdir', '-p', '-m700', '/run/user/0')
            for service_user in ('root', 'nobody'):
                service_diagnostics = []
                guest_sockets = []
                def service_command(path):
                    guest_sockets.append(path)
                    # Each failed precondition announces itself on stderr so
                    # a startup failure identifies which check failed.
                    return ['sh', '-c',
                            'test -t 0 || { echo "service: stdin is not a tty" >&2; exit 1; }; '
                            'test "$(id -un)" = "$2" || { echo "service: running as $(id -un), expected $2" >&2; exit 1; }; '
                            'exec socat -d -d "$1" EXEC:cat',
                            'carthage-service', f'UNIX-LISTEN:{path},fork', service_user]
                try:
                    async with machine.socket_service(
                            service_command, user=service_user, stderr=service_diagnostics.append) as service_socket:
                        for payload in (b'first', b'\x00\xffsecond'):
                            with socket.socket(socket.AF_UNIX) as connection:
                                connection.settimeout(10)
                                connection.connect(str(service_socket))
                                connection.sendall(payload)
                                assert connection.recv(len(payload)) == payload
                except BaseException:
                    print(f'socket service diagnostics ({service_user}):',
                          b''.join(service_diagnostics))
                    raise
                assert not service_socket.exists()
                remaining = await machine.container_exec(
                    'pgrep', '-a', '-f', str(guest_sockets[0]), _ok_code=[0, 1])
                assert remaining.stdout == b'', (remaining.stdout, b''.join(service_diagnostics))
                assert service_diagnostics and all(isinstance(chunk, bytes) for chunk in service_diagnostics)
            # Run the echo service in the background.  container_exec with
            # _bg returns a coroutine that would not complete while socat keeps
            # running, so schedule it and cancel it when we are done.
            echo_proc = asyncio.ensure_future(machine.container_exec(
                'socat', 'UNIX-LISTEN:/tmp/echo.sock,fork,reuseaddr', 'EXEC:cat',
                _bg=True, _bg_exc=False))
            import tempfile
            temporary_directory = tempfile.TemporaryDirectory
            canary = Path(machine.config_layout.local_run_dir)/'socket-forward-canary'
            canary = canary.absolute()
            canary.write_text('unchanged')

            def directory_with_entry(*args, **kwargs):
                directory = temporary_directory(*args, **kwargs)
                if kwargs.get('prefix') == 'sockfwd-':
                    (Path(directory.name)/'socket').symlink_to(canary)
                return directory

            monkeypatch.setattr(tempfile, 'TemporaryDirectory', directory_with_entry)
            monkeypatch.setattr(machine.config_layout, 'local_run_dir',
                                os.path.relpath(machine.config_layout.local_run_dir))
            try:
                with TestTiming(400):
                    async with machine.socket_forward('/tmp/echo.sock') as local_socket:
                        # The local socket exists as soon as the ssh forward is
                        # established, which can be before socat has bound its
                        # remote socket; retry until the service is reachable.
                        def echo(payload):
                            for attempt in range(40):
                                s = socket.socket(socket.AF_UNIX)
                                s.settimeout(10)
                                try:
                                    s.connect(str(local_socket))
                                    s.sendall(payload)
                                    return s.recv(len(payload))
                                except OSError:
                                    if attempt == 39:
                                        raise
                                    time.sleep(0.25)
                                finally:
                                    s.close()
                        # independent concurrent connections each get their own
                        # reply through the one forward
                        with ThreadPoolExecutor(2) as pool:
                            results = list(pool.map(echo, [b'HELLO-1', b'HELLO-2']))
                        assert results == [b'HELLO-1', b'HELLO-2']
                        # and a follow-up connection works after the first
                        assert echo(b'BINARY-\x00\x01\x02') == b'BINARY-\x00\x01\x02'
                # the forward is torn down when the context exits
                assert not local_socket.exists()
                assert canary.read_text() == 'unchanged'
            finally:
                canary.unlink(missing_ok=True)
                echo_proc.cancel()
                try:
                    await echo_proc
                except asyncio.CancelledError:
                    pass
    finally:
        await machine.delete()


def test_ssh_mount_fixup(ssh_mount_fixup):
    '''Exercise SshMountFixup: _copy copies the readable parts of a tree,
    skips unreadable entries, and never follows a symlink out of the tree.  In
    a rootless user namespace the fixture has additionally bound a
    self-owned copy over /etc/ssh so that ssh can read the system config.
    '''
    from carthage import ssh as carthage_ssh
    import os
    import pathlib
    import tempfile
    rootless = carthage_ssh._in_rootless_namespace()
    assert isinstance(rootless, bool)
    fixup = ssh_mount_fixup
    assert isinstance(fixup, SshMountFixup)
    with tempfile.TemporaryDirectory() as td:
        src = pathlib.Path(td)/'etc_ssh'
        (src/'sub').mkdir(parents=True)
        (src/'readable.conf').write_text('Host foo\n')
        (src/'sub'/'inner.conf').write_text('Host bar\n')
        outside = pathlib.Path(td)/'outside.conf'
        outside.write_text('Host outside\n')
        os.symlink(str(outside), src/'escape.conf')
        if os.getuid() != 0:
            secret = src/'secret_key'
            secret.write_text('keydata')
            os.chmod(secret, 0)
        dst = pathlib.Path(td)/'copy'
        fixup._copy(str(src), str(dst))
        assert (dst/'readable.conf').read_text() == 'Host foo\n'
        assert (dst/'sub'/'inner.conf').read_text() == 'Host bar\n'
        assert not (dst/'escape.conf').exists()  # escaping symlink not followed
        if os.getuid() != 0:
            assert not (dst/'secret_key').exists()  # unreadable skipped
    if rootless:
        assert fixup.mounted
        assert fixup.tmpdir is not None
        # /etc/ssh is now a distinct mount, owned by us
        assert os.stat('/etc/ssh').st_dev != os.stat('/etc').st_dev
        assert os.stat('/etc/ssh/ssh_config').st_uid == os.getuid()


@async_test
async def test_podman_image(ainjector):
    l = await ainjector(podman_layout)
    ainjector = l.ainjector
    await l.DebianWithAuthorizedKeys.async_become_ready()


@async_test
async def test_podman_mount(ainjector):
    l = await ainjector(podman_layout)
    ainjector = l.ainjector
    machine = l.mount_test.machine
    assert machine.mounts
    try:
        machine.stop_timeout = 0
        await machine.async_become_ready()
        async with machine.machine_running(ssh_online=False):
            await machine.container_exec('ls', '/host/etc')
    finally:
        await machine.delete()


@pytest.mark.no_rootless
@async_test
async def test_from_scratch_image(test_ainjector):
    l = await test_ainjector(podman_layout)
    ainjector = l.ainjector
    config = await test_ainjector(ConfigLayout)
    config.delete_volumes = False
    ainjector.add_provider(podman_image_volume_key, injector_access(container_image))
    await l.FromScratchDebian.async_become_ready()


@async_test
async def test_podman_ansible(ainjector):
    l = await ainjector(podman_layout)
    ainjector = l.ainjector
    machine = l.ansible_test.machine
    try:
        with TestTiming(350):
            await machine.async_become_ready()
    finally:
        await machine.delete()


@pytest.mark.requires_podman_pod
@async_test
async def test_podman_pod(ainjector):
    l = await ainjector(podman_layout)
    ainjector = l.ainjector
    pg = l.pod_group
    machine = pg.pod_member.machine
    try:
        await machine.async_become_ready()
    finally:
        try:
            await pg.pod.delete(force=True)
        except Exception:
            pass

@async_test
async def test_stamps_ignored(ainjector):
    l = await ainjector(podman_layout)
    ainjector = l.ainjector
    assert l.stamps_discarded.task_called is False
    await l.stamps_discarded.machine.async_become_ready()
    assert l.stamps_discarded.task_called is True
    await l.stamps_discarded.machine.delete()
    # Podman doesn't work very well if you do something to an instance after delete
    # So we instantiate a second instance directly with the class.
    # Note that we're instantiating to ready since we call the injector directly
    stamps_discarded_2 = await ainjector(podman_layout.stamps_discarded)
    try:
        await stamps_discarded_2.machine.async_become_ready()
        assert stamps_discarded_2.task_called
    finally:
        try: await stamps_discarded_2.machine.delete()
        except Exception: pass

@async_test
async def test_containerfile_image(ainjector):
    l = await ainjector(podman_layout)
    ainjector = l.ainjector
    try:
        await l.true_machine.machine.async_become_ready()
    finally:
        try: await l.true_machine.machine.delete()
        except Exception: pass

@async_test
async def test_dynamic_containerfile_image(layout_fixture):
    l = layout_fixture
    ainjector = l.ainjector
    try:
        await l.dynamic_machine.machine.async_become_ready()
    finally:
        try: await l.dynamic_machine.machine.delete()
        except Exception: pass

@async_test
async def test_podman_container_network(layout_fixture):
    "Test networking on a single container"
    layout = layout_fixture
    try:
        machine = layout.networked_container.machine
        model = layout.networked_container
        await layout.networked_container.machine.async_become_ready()
        assert machine.network_links is model.network_links
    except InjectionFailed as e:
        if isinstance(e.__cause__,NotImplementedError):
            pytest.xfail("Podman too old")
    finally:
        try: await layout.networked_container.machine.delete()
        except Exception: pass

@async_test
async def test_podman_network_metric(layout_fixture):
    "Test that a network's route metric is passed to podman"
    network = layout_fixture.metric_net.instantiated
    try:
        await network.async_become_ready()
        info = json.loads(str(await network.podman(
            'network', 'inspect', network.name, _log=False)))[0]
        assert info['options']['metric'] == '200'
    finally:
        try: await network.delete(force=True)
        except Exception: pass

@pytest.mark.requires_podman_pod
@async_test
async def test_podman_pod_network(layout_fixture):
    "Test networking in a pod"
    layout = layout_fixture
    try:
        try: await layout.net_pod.container.machine.async_become_ready()
        except InjectionFailed as e:
            if isinstance(e.__cause__.__cause__, NotImplementedError):
                pytest.xfail('Podman is too old')
            raise
        async with layout.net_pod.container.machine.machine_running():
            await layout.net_pod.container.machine.resolve_networking() # so it picks up the network namespace key
            await layout.net_pod.container.machine.container_exec('apt', 'update')
            machine = layout.net_pod.container.machine
            await machine.container_exec('apt', '-y', 'install', 'iproute2')
            result = await machine.container_exec('ip', 'addr', 'show')
            address =machine.network_links['eth0'].merged_v4_config.address
            assert address
            assert str(address) in str(result.stdout, 'utf-8')
            assert layout.net_pod.network_links is layout.net_pod.container.machine.network_links
    finally:
        try: await layout.net_pod.pod.delete(force=True)
        except Exception: pass

@async_test
async def test_podman_image_model(layout_fixture):
    await layout_fixture.ImageModelCustomizations.build_image()

@async_test
async def test_podman_volume(layout_fixture):
    layout = layout_fixture
    ainjector = layout.ainjector
    machine = None
    
    await layout.volume.async_become_ready()
    try:
        try:
            async with layout.volume.filesystem_access() as path:
                (path/'foo').write_text('bar')
        except  carthage.sh.ErrorReturnCode_125 as e:
            if b'unrecognized' in e.stderr:
                pytest.xfail('podman too old')
            raise
        machine = await ainjector.get_instance_async(InjectionKey(Machine, host='populated-volume-container'))
        async with machine.machine_running():
            await machine.run_command('cat', '/volume/foo')
            
    finally:
        await layout.volume.delete()
        if machine:
            await machine.delete()
        try:
            await layout.populated_volume.delete()
        except Exception:
            logger.exception('deleting populated volume')
            
        
