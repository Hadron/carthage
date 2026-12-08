# Copyright (C) 2018, 2019, 2020, 2021, 2022, 2023, 2025, Hadron Industries, Inc.
# Carthage is free software; you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License version 3
# as published by the Free Software Foundation. It is distributed
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the file
# LICENSE for details.

from __future__ import annotations
import abc
import asyncio
import contextlib
import dataclasses
import socket
import os
import os.path
import shlex
import tempfile
import typing
from pathlib import Path

from .dependency_injection import *
from .config import ConfigLayout
from .ssh import SshKey, SshAgent, RsyncPath, ssh_user_addr, ssh_handle_jump_host
from .utils import memoproperty
from . import sh, deployment
import carthage.ssh
from .setup_tasks import SetupTaskMixin, setup_task, TaskWrapperBase, TaskInspector, PathMixin
import logging
logger = logging.getLogger("carthage")


__all__ = []

MachineCommandArgs = typing.Sequence[str | os.PathLike[str]]

__all__ += ['MachineCommandArgs']


@dataclasses.dataclass(frozen=True)
class MachineCommandStream:
    """Borrowed command descriptors, valid within the command_stream context.

    read_fd reads command stdout and write_fd writes command stdin.  They may
    refer to the same full-duplex socket.  Consumers must finish using the
    descriptors before the context exits and must not close the borrowed fds.
    """

    read_fd: int
    write_fd: int


__all__ += ['MachineCommandStream']


class _MachineDiagnosticSink:
    def __init__(self, callback):
        self.callback = callback

    def write(self, data):
        if self.callback is not None:
            self.callback(data)
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.callback = None


# The asyncio loop only weakly references tasks; retain detached cleanup until done.
_machine_transport_cleanups = set()


async def _machine_transport_cleanup(awaitable):
    async def finish():
        try:
            await awaitable
        except Exception:
            logger.warning('Machine transport cleanup failed', exc_info=True)
    task = asyncio.create_task(finish())
    _machine_transport_cleanups.add(task)
    task.add_done_callback(_machine_transport_cleanups.discard)
    caller = asyncio.current_task()
    if caller is None or not caller.cancelling():
        await asyncio.shield(task)


async def _stop_machine_transport_process(process, *, graceful=False):
    if not graceful and process.process.is_alive()[0]:
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
    task = asyncio.ensure_future(process)
    try:
        await asyncio.wait_for(asyncio.shield(task), 5)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        with contextlib.suppress(sh.ErrorReturnCode):
            await task
    except sh.ErrorReturnCode:
        pass


@contextlib.asynccontextmanager
async def filesystem_from_stream(stream: MachineCommandStream):
    """Mount an SFTP command stream using passive sshfs and yield its local root.

    The stream's context must enclose this context.  The mount and local sshfs
    process are released on exit; remote command ownership stays with the caller.
    """
    path = Path(tempfile.mkdtemp(prefix='carthage-sshfs-'))
    process = None
    try:
        process = sh.sshfs('-f', '-opassive', 'machine:/', str(path),
                           _in=stream.read_fd, _out=stream.write_fd,
                           _tty_in=False, _tty_out=False, _bg=True, _bg_exc=False)
        for _ in range(100):
            if not process.process.is_alive()[0]:
                await process
                raise RuntimeError('sshfs exited before mounting')
            if os.path.ismount(path):
                break
            await asyncio.sleep(.1)
        else:
            raise TimeoutError('sshfs did not mount')
        yield path
    finally:
        async def cleanup():
            try:
                if os.path.ismount(path):
                    await sh.fusermount3('-uz', str(path), _bg=True, _bg_exc=False)
            finally:
                try:
                    if process is not None:
                        await _stop_machine_transport_process(process)
                finally:
                    if not os.path.ismount(path):
                        path.rmdir()
        await _machine_transport_cleanup(cleanup())


__all__ += ['filesystem_from_stream']


class MachineRunning:

    async def __aenter__(self):
        async with self.machine._machine_running_lock:
            if self.machine.with_running_count <= 0:
                if self.machine.running is None:
                    await self.machine.is_machine_running()
                self.machine.already_running = self.machine.running
            self.machine.with_running_count += 1
            if self.machine.running:
                if self.machine._ssh_online_required and self.ssh_online:
                    await self.machine.ssh_online()
                return
            try:
                await self.machine.start_machine()
                if self.ssh_online:
                    await self.machine.ssh_online()
                return

            except BaseException:
                self.machine.with_running_count -= 1
                raise

    async def __aexit__(self, exc, val, tb):
        async with self.machine._machine_running_lock:
            self.machine.with_running_count -= 1
            if self.machine.with_running_count <= 0 and not self.machine.already_running:
                self.machine.with_running_count = 0
                await self.machine.stop_machine()

    def __init__(self, machine, *,
                 ssh_online=None):
        self.machine = machine
        if ssh_online is None:
            ssh_online = machine.machine_running_ssh_online
        self.ssh_online = ssh_online


ssh_origin = InjectionKey('ssh-origin')
ssh_origin_vrf = InjectionKey("ssh-origin-vrf")

#: A :class:`Machine` to use as a jump host.
ssh_jump_host = InjectionKey('ssh_jump_host')


class SshMixin:
    '''
    An item that accepts ssh connections.

    :attr:`ip_address` represents  the endpoint to connect to in order to manage the resource via ssh.  In early Carthage development, this was always an IP address. More recently, this can be an IP address or hostname.

    The :data:`ssh_origin` injection key is used to look up a :class:`~carthage.container.Container` from which  the ssh should be run.  If *ssh_origin* is provided by the injector hierarchy, then Carthage enters the network namespace of the Container before running ssh. Note that the mount namespace is not typically used, so the host's ssh binary and keys are used.  There is support for using a Linux VRF within the namespace; see :func:`carthage.network.access_ssh_origin` for details.

    If the injector hierarchy provides :data:`ssh_jump_host`, then that is used as a *ProxyJump* host.

    If neither *ssh_origin* nor *ssh_jump_host* are provided then Carthage connects directly to *ip_address*.

    If *ssh_origin* is provided but not *ssh_jump_host*, then Carthage enters the network namespace of *ssh_origin* and connects to *ip_address* within the context of that namespace (possibly within a VRF within that namespace). DNS resolution for the connection to *ip_address* may be performed by the host in the host's network namespace (systemd-resolved'sNSS plugin or similar) or it may be performed in the *ssh_origin* network namespace using the host's nameserver configuration.  It is best if *ip_address* actually is an IP address to avoid this ambiguity.

    If *ssh_jump_host* is provided but not *ssh_origin*, then Carthage first connects to *ssh_jump_host* and tunnels a connection to *ip_address* within the jump host connection. The DNS resolution for the connection to *ip_address* is performed by the jump host; the DNS resolution for the connection to the jump host is performed by the host.

    If both *ssh_origin* and *ssh_jump_host* are provided:  Carthage enters the namespace of *ssh_origin*.  Within that namespace it establishes an ssh connection to *ssh_jump_host*.  Over that connection it tunnels to *ip_address*. DNS resolution for the connection to *ssh_jump_host* is ambiguous; it is best if *ip_address* is an IP address in this case.  DNS resolution to *ip_address* is performed by *ssh_jump_host*.


    '''

    _ssh_online_required = True

    @memoproperty
    def ip_address(self):
        '''The IP address or name at which this machine should be managed.'''
        try:
            return self.model.ip_address
        except AttributeError:
            raise NotImplementedError from None

    @memoproperty
    def ssh_options(self):
        jump_host_options = ssh_handle_jump_host(self.ssh_jump_host)
        if hasattr(self.model, 'ssh_options'):
            return self.model.ssh_options + jump_host_options
        return jump_host_options

    @memoproperty
    def ssh_jump_host(self):
        '''
        An :class:`SshMixin` or string to use as a jump host.
        Also supports a :class:`AbstractMachineModel` with a :attr:`machine` attribute.
        '''
        jump_host =  self.injector.get_instance(InjectionKey(ssh_jump_host, _ready=False, _optional=True))
        if isinstance(jump_host, AbstractMachineModel) and hasattr(jump_host, 'machine'):
            jump_host = jump_host.machine
        return jump_host

    @memoproperty
    def ssh_login_user(self):
        '''
        The ssh user to log in as. Defaults to root, can be set either on the machine or the model.
        '''
        try:
            if self.model.ssh_login_user:
                return self.model.ssh_login_user
        except AttributeError:
            pass
        return 'root'

    @memoproperty
    def runas_user(self):
        '''
        The user to run commands as.  Mechanisms like :class:`carthage.become_privileged.BecomePrivilegedMixin` provide a mechanism to  use a privilege gateway like ``sudo`` so that *runas_user* can differ from :attr:`ssh_login_user`.
        Can be set on the machine or model.  Defaults to root.
        '''
        try:
            if self.model.runas_user:
                return self.model.runas_user
        except AttributeError: pass
        return 'root'

    @memoproperty
    def ssh_online_retries(self):
        if hasattr(self.model, 'ssh_online_retries'):
            assert isinstance(self.model.ssh_online_retries, int), "ssh_online_retries must be `int`"
            return self.model.ssh_online_retries
        return 60

    @memoproperty
    def ssh_online_timeout(self):
        if hasattr(self.model, 'ssh_online_timeout'):
            assert isinstance(self.model.ssh_online_timeout, int), "ssh_online_timeout must be `int`"
            return self.model.ssh_online_timeout
        return 5

    @memoproperty
    def ssh(self):
        from .network import access_ssh_origin
        key_options = tuple()
        ssh_agent = None
        try:
            ssh_origin_container = self.injector.get_instance(InjectionKey(ssh_origin, _optional=True))
        except InjectionFailed:
            from .container import Container
            ssh_origin_container = self if isinstance(self, Container) else None
        ssh_key = self.injector.get_instance(InjectionKey(carthage.ssh.SshKey, _optional=True))
        if ssh_key:
            ssh_agent = ssh_key.agent # May be None
            if ssh_key.key_path:
                key_options = ("-i", ssh_key.key_path,)
            else:
                key_options = ('',)
        if ssh_agent is None:
            ssh_agent = self.injector.get_instance(carthage.ssh.SshAgent)
            if ssh_key:
                ssh_key.add_to_agent(ssh_agent)
        options = self.ssh_options + ('-F' +
                                      str(ssh_agent.ssh_config),)
        if ssh_origin_container is not None:
            ip_address = self.ip_address
            ssh_origin_container.done_future().add_done_callback(self.ssh_recompute)
            return self.injector(access_ssh_origin).bake(
                "/usr/bin/ssh",
                *key_options,
                *options,
                *self.config_layout.global_ssh_options.split(),
                ssh_user_addr(self),
                _env=ssh_agent.agent_environ)
        else:
            return sh.ssh.bake(*key_options,
                               *options,
                               *self.config_layout.global_ssh_options.split(),
                               ssh_user_addr(self),
                               _env=ssh_agent.agent_environ)

    def rsync(self, *args):
        '''
        Call rsync with given arguments.
        An argument may be a :class:`.RsyncPath` generated by :meth:`rsync_path`.  Such a path encapsulates a host name and a path.  When *rsync* is called, Carthage
        finds the appropriate ssh_origin to select the right namespace for rsync.

        Typical usage::

            await machine.rsync("file",
                rsync_path("/etc/script")
            #Copy file to /etc/script on machine
        '''
        ssh_key = self.injector.get_instance(SshKey)
        return ssh_key.rsync(*args)

    def rsync_path(self, p):
        '''
A marker in a call to :meth:`rsync` indicating that *p* should be copied to or from *self*.  Interacts with the Carthage rsync machinery to select the right network namespace.
        '''
        return RsyncPath(self, p)

    #: The command run remotely by :meth:`ssh_online`
    ssh_online_command = 'echo online'

    async def ssh_online(self):
        online = False
        last_error = None
        await self.ainjector.get_instance_async(InjectionKey(carthage.ssh.SshKey, _optional=True)) #Instantiate in case it is async
        await self.ainjector.get_instance_async(carthage.ssh.SshAgent)
        if self.ssh_jump_host:
            await self.ssh_jump_host.ssh_online()
        logger.debug(f'Waiting for {self.name} to be ssh_online')
        for i in range(self.ssh_online_retries):
            try:
                await self.ssh(self.ssh_online_command,
                               _bg=True, _bg_exc=False,
                               _timeout=self.ssh_online_timeout)
            except (sh.TimeoutException, sh.ErrorReturnCode) as e:
                last_error = e
                await asyncio.sleep(1)
                continue
            online = True
            last_error = None
            self._ssh_online_required = False
            logger.debug(f'{self.name} is ssh_online')
            break
        if not online:
            if isinstance(last_error, sh.TimeoutException):
                raise TimeoutError("{} not online".format(self.ip_address)) from last_error
            else:
                raise TimeoutError(f'{self.ip_address} not online: {last_error}') from last_error


    def ssh_recompute(self, *args):
        try:
            del self.__dict__['ssh']
        except KeyError:
            pass
        self._ssh_online_required = True

    @classmethod
    def clear_ssh_known_hosts(cls, config_layout):
        try:
            os.unlink(
                os.path.join(config_layout.state_dir, "ssh_known_hosts"))
        except FileNotFoundError:
            pass

    def ssh_rekeyed(self):
        "Indicate that this host has been rekeyed"
        try:
            self.ip_address
        except NotImplementedError:
            return
        try:
            sh.ssh_keygen(
                "-R", self.ip_address,
                f=os.path.join(self.config_layout.state_dir, "ssh_known_hosts"))
        except sh.ErrorReturnCode:
            pass

class ResolvableModel(Injectable):

    '''
    In a :class:`carthage.modeling.CarthageLayout` all the models are instantiated as part of bringing the layout to ready.  This permits models to contribute to a shared understanding of networking and other global aspects of the layout.

    This class represents  a model that can be instantiated and *resolved*.  A layout will instantiate all :class:`ResolvableModel` objects in the scope of its injector that have a name constraint on their :class:`InjectionKey`.

    This class is defined here rather than in the modeling layer so that :class:`AbstractMachineModel` does not need to depend on the modeling layer.

    Subclasses of this model will typically need to override default_class_injection_key and probably supplimentary_injection_keys.

    '''

    async def resolve_model(self, force):
        pass

#: If this key is provided in the injector context of a :class:`NetworkedModel`, then that model assumes it is in the namespace of the :class:`NetworkedModel` or :class:`Machine` providing this key.  Rather than resolving the network config, the *network_links* property of the object providing this key is reused.
network_namespace_key = InjectionKey('carthage.machine.network_namespace', _ready=False)

class NetworkedMixin:

    '''Represents something like a :class:`AbstractMachineModel` or a :class:`carthage.podman.PodmanPod` that generates a set of network_links from a :class:`~NetworkConfig`.

    When :meth:`resolve_networking` is called, if *self.injector* provides ``carthage.machine.network_namespace_key``,  then the network_links are reused from the object providing that dependency.  Typical usage is for a :class:`~carthage.oci.OciPod` or similar network namespace in which a :class:`AbstractMachineModel` will be run to provide *network_namespace_key*.


    '''

    network_links: typing.Mapping[str, carthage.network.NetworkLink]


    async def resolve_networking(self, force: bool = False):
        '''
            Adds all :class:`carthage.network.NetworkLink` objects specified in the :class:`carthage.network.NetworkConfig`  to the network_links property.

        :param force: if True, resolve the network config even if it has already been resolved once.

        '''
        from carthage.network import NetworkConfig
        if not force and self.network_links:
            return
        try:
            if hasattr(self, 'ainjector'):
                ainjector = self.ainjector
            else:
                ainjector = self.injector(AsyncInjector)
            network_namespace = await ainjector.get_instance_async(InjectionKey(network_namespace_key, _optional=True, _ready=False))
            if network_namespace and network_namespace is not self:
                await network_namespace.resolve_networking(force=force)
                self.network_links = network_namespace.network_links
                return
            network_config = await ainjector.get_instance_async(InjectionKey(NetworkConfig, _ready=True))
        except KeyError:
            return
        if network_config is None:
            return
        result = await ainjector(network_config.resolve, self)

    async def resolve_model(self, force:bool=False):
        await self.resolve_networking(force=force)
        if isinstance(self,ResolvableModel):
            return await super().resolve_model(force=force)

class NetworkedModel(NetworkedMixin, ResolvableModel):

    '''A NetworkedMixin that should be available at modeling time.  Generally not a :class:`~carthage.deployment.Deployable` unless *no_generate_at_ready* is True.
    '''
    
class AbstractMachineModel(NetworkedModel):

    '''
    Represents properties of a machine that do not involve interacting with an implementation of that machine.  All the *AbstractMachineModels* in a layout can be instantiated to reason about things like network connections, configuration, and what machines will be built without instantiating any of the machines.  Typically if a :class:`Machine` has a model, the model will be made available either by setting the *model* property on the machine, or by providing a dependency for :class:`AbstractModel` in the injector in which the machine is instantiated.

    The most common concrete implementation of a machine model is :class:`carthage.modeling.MachineModel`.

    '''

    name: str

    #: If True, :meth:`Machine.start_dependencies()` will stop collecting dependencies at the injector of this model.  In the normal situation where the :class:`Machine` is instantiated within the model's dependency context, what this means is that  only system dependencies declared on the model will be started.  This may also be an :class:`InjectionKey`, an :class:`Injector`, or an :class:`Injectable`.  Se the documentation of :meth:`Machine.start_dependencies()`.
    override_dependencies: typing.Union[bool, Injector, Injectable, InjectionKey] = False

    @classmethod
    def default_class_injection_key(self):
        if hasattr(self, 'name'):
            return InjectionKey(AbstractMachineModel, host=self.name)
        else:
            return super().default_class_injection_key()

    @classmethod
    def supplementary_injection_keys(cls, k):
        name = None
        if 'host' in k.constraints:
            name =k.constraints['host']
        elif 'name' in k.constraints:
            name = k.constraints['name']
        if name:
            yield InjectionKey(ResolvableModel, name=name)
        yield from super().supplementary_injection_keys(k)



@inject_autokwargs(config_layout=ConfigLayout)
class Machine(NetworkedMixin, AsyncInjectable, SshMixin):

    '''
    Represents a machine that can be interacted with.

    This is an abstract class representing the interface to machines independent of the technology being used to control them.  This class can be used for:

    * :class:`Locally run containers <carthage.container.Container>`

    * :class:`Local VMs <carthage.vm.Vm>` using KVM

    * Vmware :class:`~carthage.vmware.vm.Vm`
    * Containers or VMs run on other infrastructure.

    The main capabilities of this interface are to be able to start and stop machines, know their IP address, and connect via ssh.

    '''

    model: typing.Optional[AbstractMachineModel]
    name: str
    #: A class of :class:`~carthage.network.TechnologySpecificNetwork` that will be instantiated for the links on this NetworkedModel.
    network_implementation_class: type[carthage.network.TechnologySpecificNetwork] = None

    #: Should machine_running default to calling ssh_online
    machine_running_ssh_online: bool = True

    def __init__(self, name=None, **kwargs):
        super().__init__(**kwargs)
        if name is not None:
            self.name = name
        else:
            if not hasattr(self, 'name'):
                raise TypeError(f'name must be supplied to constructor or set in the class')
        self.with_running_count = 0
        self.already_running = False
        self.sshfs_count = 0
        self.sshfs_lock = asyncio.Lock()
        self._machine_running_lock = asyncio.Lock()
        self.injector.add_provider(InjectionKey(Machine), self)
        if not hasattr(self, 'model'):
            self.model = None
        else:
            try: self.injector._get_parent(network_namespace_key)
            except KeyError:
                self.injector.add_provider(network_namespace_key, injector_xref(None, InjectionKey(AbstractMachineModel, _ready=False)))
        self.running = None
        self.network_links = {}

    def machine_running(self, **kwargs):
        '''Returns a asynchronous context manager; within the context manager, the machine is expected to be running unless :meth:`stop_machine` is explicitly called.
'''
        return MachineRunning(self, **kwargs)

    @property
    def full_name(self):
        return self.config_layout.container_prefix + self.name

    #: If true, use self.filesystem_access for rsync, otherwise use ssh.
    rsync_uses_filesystem_access:bool = False

    async def deploy(self):
        await self.async_become_ready()
        self.already_running = True # In case we are running because of MachineRunning elsewhere
        await self.start_machine()

    @property
    def deployable_names(self):
        if hasattr(super(), 'deployment_names'):
            extra = super().deployment_names
        else: extra = []
        return ['machine:'+self.name, *extra]
        
    async def dynamic_dependencies(self):
        '''See :func:`carthage.deployment.Deployable.dynamic_dependencies` for documentation.
        Returns technology specific networks for links where that is possible.
        '''
        if not self.network_implementation_class: return []
        await self.resolve_networking()
        results = []
        network_class = self.network_implementation_class
        for l in self.network_links.values():
            if l.local_type: continue
            instance = await l.net.access_by(network_class, ready=False)
            results.append(instance)
        return results

    async def start_dependencies(self):
        '''Interface point that should be called by :meth:`start_machine` to start any dependent machines such as routers needed by this machine.

         Default behavior is provided for machines with :class:`AbstractMachineModels` attached to thennn *model* property.  In this case,  any providers of ``InjectionKey(SystemDependency)`` with a name constraint are collected.  These objects are called  with an AsyncInjector.  For example :class:`carthage.system_dependency.MachineDependency` will start some other machine and optionally wait for it to become online.

        In typical usage, the *Machine* is contained in the injector
        context of its model.  Dependencies for the current machine
        may be added directly to its model's injector.  Dependencies
        shared among a group of machines may be added to injector
        contexts that contain the model.  For example::

            network.injector.add_provider(MachineDependency("router.network"))
            # But the fileserver also needs the domain controller
            network.fileserver_model.injector.add_provider(MachineDependency("domain-controller.network"))

        But in such a situation, the router itself should not depend on itself.  Two approaches are possible.  The first is to mask out the dependency in the router's model::

            ignore_system_dependency(network.router_model.injector, MachineDependency("router.network"))

        Another mechanism is available: the *override_dependencies* property of :class:`AbstractMachineModel`.  This property controls how far up the injector chain to look for dependencies:

        true
            Only consider dependencies directly defined on the model or the Machine.  Does not work correctly if the *self.injector* is not in the injector context of *self.model.injector*.

        an :class:`~Injector`
            Filter out dependencies declared between the parent of the model injector and the provided injector, inclusive.  So, consider a machine in a network in an enclave.  If the enclave's injector is provided, then injectors declared on the enclave and network will be ignored, but dependencies declared at a level larger than the enclave will still be started.

        an :class:`~Injectable`
            Filter out dependencies between the machine model and the injector contained in the Injectable inclusive.

        an :class:`~InjectionKey`
            Instantiate the key, and assume it is an Injectable.  Treat as that injectable

        For finer grain control, implementations can override this method.

        '''
        from carthage.system_dependency import MachineDependency, SystemDependency
        def callback(d):
            def cb(future):
                try:
                    future.result()
                except BaseException:
                    logger.exception(f"Error resolving {d}:")
            return cb

        def filter_dependencies(k):
            if 'name' not in k.constraints:
                return False
            if k in filter_keys:
                return False
            return True
        if not hasattr(self, 'model'):
            return
        logger.debug(f'Starting dependencies for {self.name}')
        stop_at = None
        model = self.model
        override_dependencies = model and model.override_dependencies
        if override_dependencies is True:
            stop_at = model.injector
            filter_keys = tuple()
        elif not override_dependencies:
            filter_keys = tuple()
        else:
            if isinstance(override_dependencies, InjectionKey):
                override_dependencies = await self.ainjector.get_instance_async(InjectionKey(override_dependencies, _ready=False))
            if isinstance(override_dependencies, Injectable):
                override_dependencies = override_dependencies.injector
            if not isinstance(override_dependencies, Injector):
                raise TypeError(
                    "override_dependencies must be boolean, an InjectionKey resolving to an INjectable, an Injectable, or an injector")
            filter_keys = model.injector.parent_injector.filter(
                SystemDependency, ['name'],
                stop_at=override_dependencies)
            logger.debug("Ignoring dependencies: %s", " ".join([k.name for k in filter_keys]))

        results = await self.ainjector.filter_instantiate_async(SystemDependency, filter_dependencies, ready=True, stop_at=stop_at)
        futures = []
        for k, d in results:
            future = asyncio.ensure_future(d(self.ainjector))
            future.add_done_callback(callback(d))
            futures.append(future)
        await asyncio.gather(*futures)

    def setup_task_event_keys(self):
        return self.supplementary_injection_keys(InjectionKey(Machine, host=self.name))

    async def start_machine(self):

        '''
        Must be overridden.  Start the machine.
        '''
        self.injector.emit_event(InjectionKey(Machine),
                                 "start_machine", self,
                                 adl_keys={InjectionKey(Machine, host=self.name)} |
                                 set(self.supplementary_injection_keys(InjectionKey(Machine, host=self.name))))

    async def stop_machine(self):
        ''' Must be overridden; stop the machine.
        '''
        self.injector.emit_event(InjectionKey(Machine),
                                 "stop_machine", self,
                                 adl_keys={InjectionKey(Machine, host=self.name)} |
                                 set(self.supplementary_injection_keys(InjectionKey(Machine, host=self.name))))
        self._ssh_online_required = True

    async def is_machine_running(self):
        '''
:return: Whether the machine is running

        Probe whether the machine is running and set self.running appropriately.  It is most important that running be set accurately when :meth:`start_machine` and :meth:`stop_machine` can start or stop the machine.  For :class:`BareMetalMachine` it is reasonable to assume that the machine is running.  This interface point should not call :meth:`ssh_online` or confirm the machine is on the network.
        '''
        raise NotImplementedError

    def __repr__(self):
        res = f"<{self.__class__.__name__} name:{self.name} "
        try:
            res += f"ip_address:{self.ip_address}"
        except Exception:
            pass
        res += ">"
        return res

    async def apply_customization(self, cust_class, method='apply', **kwargs):
        '''
        Apply a :class:`BaseCustomization` to this machine..

        :parameter stamp: A distinguisher for stamps created by the customization.  The stamp will include this value as well as the stamp from the :func:`setup_task`.

        '''
        customization = await self.ainjector(cust_class, apply_to=self, **kwargs)
        meth = getattr(customization, method)
        return await meth()

    def _apply_to_filesystem_customization(self, customization):
        '''
        Adapts the customization to this type of machine.  Overridden in machines that can customize a filesystem without booting.
        '''
        customization.customization_context = customization._machine_context()

    async def run_command(self,
                        *args,
                        _bg=True,
                        _bg_exc=False,
                          _user=None,
                          **kwargs):
        '''
        This method is the machine-specific part of :meth:`run_command`.  Override in subclasses if there is a better way to run a command than sshing into a machine.  This method is async, although that is not reflected in the signature because this implementation returns an awaitable.

        :param user: The user to run as.  defaults to :attr:`runas_user`.

        This implementation calls :meth:`ssh`.
        Ssh has really bad quoting; it effectively  removes one level of quoting from the input.
        This handles quoting and  makes sure each argument is a separate argument on the eventual shell;
        it works like :meth:`carthage.container.Container.container_command` and is used to give a consistent interface by :meth:`run_command`.
        By the time *run_command* is awaited, the command will have completed.
'''
        if _user is None:
            _user = self.runas_user
        if _user != self.ssh_login_user:
            raise ValueError(f'{self.__class__.__qualname__} Does not support runas_user different than ssh_login_user; consider BecomePrivilegedMixin or another privilege management solution.')
        args = [str(a) if isinstance(a,Path) else a for a in args]
        return await self.ssh(
            shlex.join(args),
            _bg=_bg, _bg_exc=_bg_exc, **kwargs)


    def _ssh_command_args(self, command, user):
        if user != self.ssh_login_user:
            raise ValueError('SSH command user differs from ssh_login_user; use BecomePrivilegedMixin')
        if isinstance(command, (str, bytes)) or not command:
            raise TypeError('command must be a nonempty argument sequence')
        return [os.fspath(arg) for arg in command]

    @contextlib.asynccontextmanager
    async def _ssh_service_directory(self, user):
        self._ssh_command_args(['true'], user)
        directory = str(await self.run_command(
            'sh', '-c', 'mktemp -d "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/carthage-service.XXXXXXXX"',
            _user=user)).strip()
        try:
            yield Path(directory)/'socket'
        finally:
            await self.run_command('rm', '-rf', '--', directory, _user=user)

    async def _ssh_service_ready(self, path, user):
        pass

    @contextlib.asynccontextmanager
    async def socket_service(self, command: typing.Callable[[Path], MachineCommandArgs], *,
                             user: str | None = None,
                             stderr: typing.Callable[[bytes], None] | None = None):
        """Run a foreground command serving a Unix socket and yield its local path.

        command receives an absolute guest socket path and returns argv.  user
        defaults to runas_user.  Each local connection opens an independent guest
        connection.  Entry establishes socket availability, not protocol readiness.
        The context owns the local transport and temporary socket resources.
        SSH uses a remote PTY, whose hangup normally stops the foreground service.
        Remote teardown is best effort: network failures can delay it.  Services
        should enforce an idle timeout to bound abandoned service lifetimes.

        stderr receives diagnostic bytes from command stdout/stderr in arbitrary
        chunks; callbacks must return promptly.  Transport implementations document
        limitations on diagnostic delivery.  SSH merges remote stdout/stderr
        through the PTY (including terminal newline processing).
        """
        user = self.runas_user if user is None else user
        stack = contextlib.AsyncExitStack()
        sink = _MachineDiagnosticSink(stderr) if stderr is not None else None
        try:
            await stack.enter_async_context(self.machine_running(ssh_online=True))
            path = await stack.enter_async_context(self._ssh_service_directory(user))
            args = command(path)
            if isinstance(args, (str, bytes)) or not args:
                raise TypeError('command must be a nonempty argument sequence')
            argv = self._ssh_command_args(args, user)
            process = self.ssh('-tt', 'cd / && exec ' + shlex.join(argv),
                               _out=sink, _err=sink,
                               _tty_in=False, _tty_out=False, _bg=True, _bg_exc=False)
            stack.push_async_callback(_stop_machine_transport_process, process)
            for _ in range(100):
                if not process.process.is_alive()[0]:
                    await process
                    raise RuntimeError('Socket service exited before creating its socket')
                try:
                    await self.run_command('test', '-S', str(path), _user=user)
                    break
                except sh.ErrorReturnCode:
                    await asyncio.sleep(.1)
            else:
                raise TimeoutError('Socket service did not create its socket')
            await self._ssh_service_ready(path, user)
            local = await stack.enter_async_context(self.socket_forward(path, user=self.ssh_login_user))
            async def watch_service():
                while process.process.is_alive()[0]:
                    await asyncio.sleep(.1)
                local.unlink(missing_ok=True)
            watcher = asyncio.create_task(watch_service())
            async def stop_watcher():
                watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher
            stack.push_async_callback(stop_watcher)
            yield local
            if not process.process.is_alive()[0]:
                await process
                raise RuntimeError('Socket service exited unexpectedly')
        finally:
            try:
                await _machine_transport_cleanup(stack.aclose())
            finally:
                if sink is not None:
                    sink.close()

    @contextlib.asynccontextmanager
    async def command_stream(self, command: MachineCommandArgs, *, user: str | None = None,
                             stderr: typing.Callable[[bytes], None] | None = None):
        """Run argv as user and expose its stdin/stdout as a connected byte stream.

        user defaults to runas_user.  Yield borrowed MachineCommandStream file
        descriptors suitable for child stdin/stdout, without a terminal.  Consumers
        must finish before leaving the context.  stderr receives separate diagnostic
        byte chunks where supported; callbacks must return promptly.

        Context exit closes command stdin, allowing EOF-sensitive commands to
        finish, then releases the local transport after a bounded grace period.
        It does not guarantee termination of commands that ignore EOF.
        Observable nonzero command exit raises on normal context exit.  Transport
        implementations document half-close and remote exit-status limitations.
        """
        user = self.runas_user if user is None else user
        self._ssh_command_args(command, user)
        local, remote = socket.socketpair()
        sink = _MachineDiagnosticSink(stderr) if stderr is not None else None
        process = None
        stack = contextlib.AsyncExitStack()
        try:
            await stack.enter_async_context(self.machine_running(ssh_online=True))
            argv = self._ssh_command_args(command, user)
            process = self.ssh('-T', 'cd / && exec ' + shlex.join(argv),
                               _in=remote.fileno(), _out=remote.fileno(), _err=sink,
                               _tty_in=False, _tty_out=False, _bg=True, _bg_exc=False)
            async def stop_stream():
                # sh duplicates descriptors; close the write half explicitly so
                # the SSH input helper sees EOF before waiting for remote exit.
                with contextlib.suppress(OSError):
                    local.shutdown(socket.SHUT_WR)
                await _stop_machine_transport_process(process, graceful=True)
            stack.push_async_callback(stop_stream)
            remote.close()
            yield MachineCommandStream(local.fileno(), local.fileno())
            # Close the command's stdin so EOF-sensitive commands can finish,
            # then wait briefly for the process to exit so its exit status is
            # surfaced.  A short process death can lag delivery of stream EOF,
            # so this uses wait(timeout), which re-polls, instead of a single
            # liveness check.  Commands that ignore stdin EOF pass the timeout;
            # the bounded cleanup below releases the transport.
            with contextlib.suppress(OSError):
                local.shutdown(socket.SHUT_WR)
            try:
                await asyncio.get_running_loop().run_in_executor(
                    None, process.wait, 1)
            except sh.TimeoutException:
                pass
        finally:
            remote.close()
            with contextlib.suppress(OSError):
                local.shutdown(socket.SHUT_WR)
            try:
                await _machine_transport_cleanup(stack.aclose())
            finally:
                local.close()
            if sink is not None:
                sink.close()

    @contextlib.asynccontextmanager
    async def socket_forward(self, path, user=None):
        '''Return an async context exposing a remote Unix stream socket locally.

        The context yields a local socket Path supporting independent concurrent
        connections to *path*.  Each connection to the yielded socket opens its
        own connection to *path* on this machine.  The target path must be
        absolute; local paths may be relative.  Implementations must preserve
        socket pathnames or reject names their transport cannot represent.
        Existing entries at listener paths are unlinked before binding.

        The caller must ensure that unauthorized users cannot modify the target
        socket's containing directory or replace directory entries used to reach
        it.  Normal filesystem symlink and permission semantics apply; the target
        service may replace its socket between connections.

        The default implementation is an SSH local forward
        (``ssh -N -L local:path``), so the remote connection is made as
        :attr:`ssh_login_user`; passing a different *user* raises
        :class:`ValueError`, as :meth:`run_command` does.  Implementations that
        transport bytes by another means (for example SSM, used by
        :class:`~carthage_aws.AwsSsmMixin`) override this method.

        This is byte-stream forwarding, not Unix ancillary-message forwarding:
        original peer credentials and file descriptors are not transported.
        The SSH forward is terminated and the local socket removed on exit.
        '''
        user = self.runas_user if user is None else user
        if user != self.ssh_login_user:
            raise ValueError(f'{self.__class__.__qualname__} cannot forward a socket for runas_user different than ssh_login_user; consider BecomePrivilegedMixin.')
        path = os.fspath(path)
        if not isinstance(path, str) or not path.startswith('/'):
            raise ValueError('socket_forward requires an absolute Unix socket path')
        def validate_path(value):
            # OpenSSH's -L grammar removes backslashes/brackets and treats
            # colons and line endings as syntax, independently of shell quoting.
            if any(c in value for c in ':\\[]\x00\r\n'):
                raise ValueError('Unix socket path contains unsupported SSH forwarding syntax')
            if len(os.fsencode(value)) > 107:
                raise ValueError('Unix socket path is too long')
        validate_path(path)
        with tempfile.TemporaryDirectory(prefix='sockfwd-', dir=self.config_layout.local_run_dir) as tmp:
            local_socket = Path(tmp)/'socket'
            validate_path(str(local_socket))
            local_socket.unlink(missing_ok=True)
            process = self.ssh(
                f'-L{local_socket}:{path}',
                '-oStreamLocalBindUnlink=yes',
                '-N',
                _bg=True, _bg_exc=False)
            try:
                for _ in range(100):
                    if local_socket.exists():
                        break
                    await asyncio.sleep(.1)
                else:
                    raise TimeoutError('ssh local forward did not start')
                yield local_socket
            finally:
                process.terminate()
                with contextlib.suppress(BaseException):
                    await process
                with contextlib.suppress(OSError):
                    local_socket.unlink()

    async def sshfs_process_factory(self, user):
        if user != self.ssh_login_user:
            raise ValueError(f'{self.__class__.__qualname__} cannot set up filesystem access when runas_user != ssh_login_user')
        agent = await self.ainjector.get_instance_async(SshAgent)
        return sh.sshfs(
            '-o' 'ssh_command=' + " ".join(
                str(self.ssh).split()[:-1]),
            f'{ssh_user_addr(self)}:/',
            self.sshfs_path,
            '-f',
            _bg=True,
            _bg_exc=False,
            _env = agent.agent_environ)

    @contextlib.asynccontextmanager
    async def filesystem_access(self, user=None):

        '''
        An asynchronous context manager that makes the filesystem of the *Machine* available on a local path.

        :returns: Path at which the filesystem can be accessed while in the context.

        '''
        if user is None:
            user = self.runas_user
        async with self.machine_running(ssh_online=True):
            self.sshfs_count += 1
            try:
                # Argument for correctness of locking.  The goal of
                # sshfs_lock is to make sure that two callers are not both
                # trying to spin up sshfs at the same time.  The lock is
                # never held when sshfs_count is < 1, so it will not block
                # when the coroutine that actually starts sshfs acquires
                # the lock.  Therefore the startup can actually proceed.
                # It would be equally correct to grab the lock before
                # incrementing sshfs_count, but more difficult to
                # implement because the lock must be released by time of
                # yield so other callers can concurrently access the filesystem.
                async with self.sshfs_lock:
                    if self.sshfs_count == 1:
                        self.sshfs_path = tempfile.mkdtemp(
                            dir=self.config_layout.state_dir, prefix=self.name, suffix="sshfs")
                        st = os.stat(self.sshfs_path)
                        unmounted_dev = st.st_dev
                        self.sshfs_process = await self.sshfs_process_factory(user=user)
                        for x in range(5):
                            alive, *rest = self.sshfs_process.process.is_alive()
                            if not alive:
                                await self.sshfs_process
                                raise RuntimeError  # I'd expect that to have happened from an sh exit error already
                            st = os.stat(self.sshfs_path)
                            if st.st_dev != unmounted_dev:
                                break
                            await asyncio.sleep(0.4)
                        else:
                            raise TimeoutError("sshfs failed to mount")
                yield Path(self.sshfs_path)
            finally:
                self.sshfs_count -= 1
                if self.sshfs_count <= 0:
                    self.sshfs_count = 0
                    try:
                        self.sshfs_process.process.terminate()
                    except BaseException:
                        pass
                    dir = self.sshfs_path
                    self.sshfs_path = None
                    self.sshfs_process = None
                    await asyncio.sleep(0.2)
                    with contextlib.suppress(OSError):
                        os.rmdir(dir)


@inject_autokwargs(config_layout=ConfigLayout)
class BaseCustomization(SetupTaskMixin, AsyncInjectable):

    runas_user = None #: The user to run as

    def __init__(self, apply_to: Machine,
                 stamp=None, **kwargs):
        # Copy in the runas_user before replacing the customization with a machine
        if self.runas_user is None:
            self.runas_user = apply_to.runas_user
        if isinstance(apply_to, BaseCustomization):
            apply_to = apply_to.host
        self.host = apply_to
        if not getattr(self, 'description', None):
            self.description = self.__class__.__name__
        self.stamp_stem = stamp or self.__class__.__name__
        super().__init__(**kwargs)

    @classmethod
    def default_class_injection_key(cls):
        description = cls.description or cls.__name__
        return InjectionKey(cls, description=description)

    # We do not run setup_tasks on construction
    async_ready = AsyncInjectable.async_ready

    @memoproperty
    @contextlib.asynccontextmanager
    async def customization_context(self):
        '''Can be overridden; context in which customization tasks are run.
'''
        try:
            yield
        finally:
            pass

    @property
    def stamp_subdir(self):
        return self.host.stamp_subdir

    def create_stamp(self, stamp, contents):
        stamp = f'{self.stamp_stem}-{stamp}'
        return self.host.create_stamp(stamp, contents)

    def check_stamp(self, stamp):
        stamp = f'{self.stamp_stem}-{stamp}'
        return self.host.check_stamp(stamp)

    def delete_stamp(self, stamp):
        stamp = f'{self.stamp_stem}-{stamp}'
        return self.host.delete_stamp(stamp)

    def inspect_setup_tasks(self):
        return super().inspect_setup_tasks(
            stamp_stem=self.stamp_stem+'-',
            instance_injector_id=id(self.host.injector))

    async def last_run(self):
        '''
        :return: the most recent time any setup task on this Customization has run against the given host. Returns false if the tasks definitely need to run.
        '''
        last_run = 0.0
        for t in self.setup_tasks:
            run_task, last_run = await t.should_run_task(self, last_run, ainjector=self.ainjector)
            if run_task:
                return False  # We're a check_completed function not a should_run function
        return last_run

    async def apply(self):
        ''' Run setup tasks against host'''
        return await self.ainjector(self.run_setup_tasks, context=self.customization_context)

    def __getattr__(self, a):
        if a in ('ssh', 'ip_address', 'start_machine', 'stop_machine',
                 'filesystem_access',
                 'model',
                 'name', 'ansible_inventory_name',
                 'machine_running', 'running',
                 'name', 'full_name',
                 'apply_customization'):
            return getattr(self.host, a)
        raise AttributeError(f"'{self!r}' has no attribute '{a}'")

    def __repr__(self):
        return f"<{self.__class__.__name__} description:\"{self.description}\" for {self.host.name}>"

    #: A description of the customization for inclusion in task logging
    description = ""

    def run_command(self, *args, _user=None, **kwargs):
        if _user is None:
            _user = self.runas_user
            return self.host.run_command(
                *args, _user=_user,
                **kwargs)


class MachineCustomization(BaseCustomization):

    '''A customization class for running customizations on running machines.'''

    @property
    def customization_context(self):
        return self.host.machine_running()


class ContainerCustomization(BaseCustomization):

    '''A customization class for running tasks on :class:`~carthage.container.Container` instances or :class:`~carthage.image.ImageVolume` instances without actually booting the container.  May also run on objects providing :meth:`_apply_to_container_customization` like :class:`carthage.podman.PodmanContainer`.  This is valuable for tasks used in image production that want to manipulate the filesystem.
'''

    def __init__(self, apply_to, **kwargs):
        if not hasattr(apply_to, '_apply_to_container_customization'):
            raise TypeError(f'{self.__class__.__name__} can only be applied to Containers or ImageVolumes')
        super().__init__(apply_to=apply_to, **kwargs)
        apply_to._apply_to_container_customization(self)

    @memoproperty
    def path(self):
        return self.host.volume.path

    def __getattr__(self, a):
        if a in ('container_command', ):
            return getattr(self.host, a)
        else:
            return super().__getattr__(a)


class FilesystemCustomization(BaseCustomization):

    '''
    A Customization class for interacting with the filesystem either of a :class:`carthage.container.Container`, :class:`ImageVolume` or :class:`Machine`.  If possible (for containers and image volumes), do not actually boot the machine.

    *path* is a local representation of the target's filesystem: for a Machine it is an sshfs mount of the machine's root (see :meth:`Machine.filesystem_access`), for a Container or ImageVolume it is a local volume path.  Path operations on it (``mkdir``, ``open``, ...) therefore act on the target's filesystem.  Commands are different: :meth:`run_command` executes on the target itself, so paths passed to commands must be as seen from the target (e.g. ``/etc/foo``), not as seen from *path*.
'''

    def __init__(self, apply_to, **kwargs):
        super().__init__(apply_to, **kwargs)
        self.host._apply_to_filesystem_customization(self)

    @contextlib.asynccontextmanager
    async def _machine_context(self):
        async with self.host.machine_running(), self.host.filesystem_access(user=self.runas_user) as path:
            self.path = path
            yield
            return


class CustomizationInspectorProxy(PathMixin):

    def __init__(self, obj, stamp):
        self.obj = obj
        self.stamp_stem = stamp


    def check_stamp(self, s, *args):
        return self.obj.check_stamp(self.stamp_stem+'-'+s, *args)


    @property
    def logger_for(self):
        return self.obj.logger_for

    @property
    def stamp_subdir(self):
        return self.obj.stamp_subdir

    def __repr__(self):
        return f'CustomizationInspectorProxy({repr(self.obj)})'

class CustomizationWrapper(TaskWrapperBase):

    customization: typing.Type[BaseCustomization]

    def __init__(self, customization, before=None, **kwargs):
        self.customization = customization
        if before:
            kwargs['order'] = before.order - 1
        try:
            if kwargs['order'] is None:
                del kwargs['order']
        except AttributeError:
            pass
        kwargs['description'] = getattr(customization, 'description', None) or customization.__name__
        super().__init__(**kwargs)

    @memoproperty
    def stamp(self):
        raise RuntimeError('This CustomizationTask was never assigned to a SetupTaskMixin')

    async def func(self, machine):
        await machine.apply_customization(self.customization, stamp=self.stamp)

    async def should_run_task(self, obj, dependency_last_run=0.0, *, introspection_context=None, ainjector):
        res = await obj.apply_customization(self.customization, method="last_run", stamp=self.stamp)
        # unfortunately if we return a last_run and one of our
        # dependencies has run more recently, we will continue to
        # generate unneeded task runs because we never inject our
        # dependency's last run into the customization so we never
        # update our last_run time.
        if not res: return True, dependency_last_run
        if res > dependency_last_run:
            dependency_last_run = res
        return False, dependency_last_run

    def inspect(self, obj, instance_injector_id=None):
        if instance_injector_id is None:
            instance_injector_id = id(obj.injector)
        proxy = CustomizationInspectorProxy(obj, self.stamp)
        prev_inspector = None
        for t in self.customization.class_setup_tasks():
            prev_inspector = TaskInspector(task=t, from_obj=proxy, previous=prev_inspector)
            prev_inspector.stamp = self.stamp+'-'+prev_inspector.stamp
            prev_inspector.instance_injector_id = instance_injector_id
            yield prev_inspector


def customization_task(c: BaseCustomization, order: int = None,
                       before=None):
    '''
    :return: a setup_task for using a particular :class:`Customization` in a given :class:`Machine`.

    Usage::

        # in a machine
        add_packages = customization_task(AddOurPackagesCustomization)

    '''
    return CustomizationWrapper(customization=c,
                                order=order,
                                before=before)


@inject_autokwargs(ssh_key=InjectionKey(SshKey, _ready=True, _optional=True))
class BareMetalMachine(Machine, SetupTaskMixin, AsyncInjectable):

    '''Represents physical hardware that Carthage cannot start or stop
    '''

    running = False

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if deployment.destroy_policy not in self.injector:
            self.injector.add_provider(deployment.destroy_policy, deployment.DeletionPolicy.retain)

    async def start_machine(self):
        if self.running:
            return
        await self.start_dependencies()
        await super().start_machine()
        await self.ssh_online()
        self.running = True

    async def stop_machine(self):
        await super().stop_machine()
        self.running = False

    async def async_ready(self):
        await self.run_setup_tasks()
        await super().async_ready()

    async def is_machine_running(self):
        return self.running

    async def find(self):
        '''
        See if the machine exists. Override if it is desirable to do a dns check or similar.
        '''
        return True


    async def find_or_create(self):
        await self.find()

    async def delete(self):
        raise NotImplementedError

    @memoproperty
    def stamp_subdir(self):
        return 'machines/'+self.name


def disk_config_from_model(model, default_disk_config):
    '''Return a :ref:`disk_config <disk_config>` specification from a model.  Handles *disk_sizes* and makes sure there is always an entry for the primary disk.
'''
    primary_disk_found = False
    if hasattr(model, 'disk_config'):
        for entry in model.disk_config:
            primary_disk_found = True
            yield dict(entry)  # copy the first level of the dict
    elif hasattr(model, 'disk_sizes'):
        for size in model.disk_sizes:
            primary_disk_found = True
            yield dict(size=size)
    if not primary_disk_found:
        yield from default_disk_config


__all__ += ['AbstractMachineModel',
           'ssh_origin',
           'ssh_jump_host',
           'Machine', 'MachineRunning', 'BareMetalMachine',
           'ResolvableModel', 'NetworkedMixin', 'NetworkedModel',
           'SshMixin', 'BaseCustomization', 'ContainerCustomization',
           'FilesystemCustomization',
           'MachineCustomization']
