#!/usr/bin/env python3
import os
import os.path
import sys
import signal
import json
import time
import requests
import socket
from threading import Thread
from configparser import ConfigParser

import inotify.adapters
import inotify.constants

from urllib3.connection import HTTPConnection
from urllib3.connectionpool import HTTPConnectionPool
from requests.adapters import HTTPAdapter

"""
This script is a syntomptatic fix to the flawed logic of Docker using it's embedded DNS resolver for ALL containers attached to custom networks, 
while it's not doing that on the default network.

Me, and many others (https://github.com/moby/moby/issues/19474) believe this should be configurable. 
Until this is fixed (at the time of writing this issue is 10 years old...) this script might remedy some struggle....

This script runs as a daemon and watches Docker's data dir.
If a new container creation is observed then it considers a number of criteria (see below).
If it decides to do so, then it overwrites the container's `resolv.conf` with the host's externally.
This is a supported behavior from Docker, it should no longer update that file by itself then,...

This does not fix the root cause, as the embedded dns server is still started by docker, but the containers will ignore it.

Keep in mind that because this script can only react **AFTER** the container is created (and usually started), then there might bit a gap (few hundreds of milliseconds)
before the resolv.conf file is updated. This may fail some containers that try to resolve names instantly after startup. Please keep that in mind.

The criteria that is considered:
- Container name is defined in a static list (`<conf_dir>/containers` or `<conf_dir>/containers.d/*`)
- Any of the attached networks to the container has a name that is defined in a static list (`<conf_dir>/nets` or `<conf_dir>/nets.d/*`)
- Any of the attached networks to the container has the label `hack-use-host-resolvconf` with a truthy value on them.
- The container has the label `hack-use-host-resolvconf` with a truthy value on them. (Disabled by default! See below)

All of these criteria can be disabled/enabled in the config file.

The container label checking is disabled by default. 
The reason behind this is that Docker does not differentiate between labels set during build or labels applied when running the container.
So it is possible that a "malicious" container image sets the label build time, then their /resolv.conf would be updated as well.
This may lead to unintendedly exposing the host's resolv.conf.

The daemon needs a single config folder defined (`<conf_dir>`) as it's first argument. So it should be started like this: `python3 docker_resolver_fixer.py <conf_dir>`.
This folder is typically `/etc/docker_resolver_fixer/`.
It also requires permissions to access the docker data folder (`/var/lib/docker`) and the docker socket (to get the labels of the networks).
It can only work with a local docker daemon, remote docker sockets not supported!

The only mandatory file in the `<conf_dir>` is a file named `config` that is the configuration for the daemon.

Example config file:
```ini
[config]
host_resolvconf=/etc/resolv.conf
use_static_nets=true
use_static_containers=true
use_net_labels=true
use_container_labels=false
```

The format for the lists (`<conf_dir>/containers`, `<conf_dir>/containers.d/*`, `<conf_dir>/nets` or `<conf_dir>/nets.d/*`) is simple.
It's just a plain text file with one element per line.

Let's take a practical example: If you only want the container named docker-in-docker to have it's resolv.conf to be the same as the host's, then you have to use the following config:
```ini
[config]
host_resolvconf=/etc/resolv.conf
use_static_nets=false
use_static_containers=true
use_net_labels=false
use_container_labels=false
```

And put a single line in `<conf_dir>/containers`, that is `docker-in-docker`.
"""

DOCKER_CONTAINERS_DIR = "/var/lib/docker/containers"
DOCKER_SOCKET = "/var/run/docker.sock"
LABEL = "hack-use-host-resolvconf"  # Can be applied on both nets and containers

# The following three classes are used to access the docker socket


class UnixSocketConnection(HTTPConnection):
    def __init__(self):
        super().__init__("localhost")

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(DOCKER_SOCKET)


class UnixSocketConnectionPool(HTTPConnectionPool):
    def __init__(self):
        super().__init__("localhost")

    def _new_conn(self):
        return UnixSocketConnection()


class UnixSocketAdapter(HTTPAdapter):
    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        return UnixSocketConnectionPool()


def truthy_str(val: str) -> bool:
    return val.lower() in ["yes", "true", "1", "on"]


def any_in(needles: list[any], haystack: list[any]) -> bool:
    for needle in needles:
        if needle in haystack:
            return True
    return False


class FixerThread(Thread):
    """
    We may need to wait for some pre and post requisites, let's handle those in threads...

    This thread will be started for every new container started. It will gather data, decide if fix needed and applies the fix. Then it exits.
    """

    def __init__(self, container_data_path: str, container_id: str, static_nets: set[str], static_containers: set[str], check_net_label: bool, check_container_label: bool, host_resolvconf: str,):
        super().__init__()
        self._container_data_path = container_data_path
        self._container_id = container_id

        self._static_nets = static_nets.copy()  # This will be empty if mechanism disabled
        self._static_containers = static_containers.copy()  # This will be empty if mechanism disabled
        self._check_net_label = check_net_label
        self._check_container_label = check_container_label

        self._host_resolvconf = host_resolvconf

        self._active = True
        self._session = requests.Session()
        self._session.mount("http://docker/", UnixSocketAdapter())

    def _log(self, *args, **kwargs):
        print(f"{self._container_id}:", *args, **kwargs)

    def _get_net_labels(self, net_name: str) -> dict:
        # This is stored in sqlite, so it's easier to access it from the API...
        resp = self._session.get(f"http://docker/networks/{net_name}")
        resp.raise_for_status()

        return resp.json()['Labels'] or {}

    def _generate_new_resolv_conf(self) -> str:
        with open(self._host_resolvconf, "rt") as f:
            return "# Generated by Docker custom network resolver fixer by Marcsello\n\n" + f.read()

    def _check_if_fix_needed(self, container_name: str, container_networks: list[str], container_labels: dict[str, any]) -> bool:
        if len(container_networks) == 0 and not (self._check_container_label or self._static_containers):
            # Quick path
            self._log("Container does not seem to be attached to any networks and container based checks are disabled.")
            return False

        if container_name in self._static_containers:
            self._log(f"Container name '{container_name}' is set in the static containers config. Fixing!")
            return True

        if any_in(self._static_nets, container_networks):
            self._log("Network name is set in the static nets config. Fixing!")
            return True

        if self._check_container_label:
            if LABEL in container_labels:
                label_val = str(container_labels[LABEL])
                if truthy_str(label_val):
                    self._log(f"Container has {LABEL}={label_val}. Fixing!")
                    return True

        if self._check_net_label:  # leave the slowest check at the end which may do multiple api calls to the docker daemon
            for net in container_networks:
                labels = self._get_net_labels(net)
                if LABEL in labels:
                    label_val = str(labels[LABEL])
                    if truthy_str(label_val):
                        self._log(f"Net {net} has {LABEL}={label_val}. Fixing!")
                        return True

        return False

    def cancel(self):  # This may be called on an already stopped thread...
        self._active = False

    def run(self):
        # Try to read the container config first, and figure out attached nets
        conf_file = os.path.join(self._container_data_path, "config.v2.json")

        # Data that we may use to decide if fix is needed...
        container_networks = []
        container_name = ""
        container_labels = {}

        # The path of the resolv.conf on the host that is mounted in the container
        # Actually it is a deterministic path, but I think it's nicer to get it from the config
        # Also it seems to appear later in the container creation process, so we can use it as a canary to see if the container is ready
        container_resolvconf_path = None

        # Try to read current config and extract the info we are interested in...
        while True:
            if not self._active:  # I'm lazy to implement a proper lifecycle here, so I'll just sprinkle these all around the thread...
                return

            try:
                with open(conf_file, "r") as f:
                    container_config = json.load(f)
            except Exception as e:
                self._log("Failed to read config:", e, "Retrying...")
                time.sleep(0.2)
                continue

            try:
                container_networks = list(container_config['NetworkSettings']['Networks'].keys())
                container_name = container_config['Name'].removeprefix('/')
                container_labels = container_config['Config']['Labels']

                container_resolvconf_path = container_config['ResolvConfPath']
            except Exception as e:
                self._log("Failed to extract data:", e, "Retrying...")
                time.sleep(0.2)
                continue

            if (not container_name) or (not container_resolvconf_path):
                self._log("Some properties are missing. Retrying...")
                time.sleep(0.2)
                continue

            assert container_config["ID"] == self._container_id  # Make sure we are not messing it up...

            # alles gut
            self._log(f"Config read successful! Container name: {container_name} networks: {container_networks} resolv.conf path: {container_resolvconf_path}")
            break

        if not self._active:
            return

        # check if fix needed...
        if not self._check_if_fix_needed(container_name, container_networks, container_labels):
            self._log("This container does not need to be fixed. Nothing to do...")
            return

        # do the fix
        desired_resolvconf = self._generate_new_resolv_conf()
        current_resolvconf = None

        # read current resolvconf
        while True:
            if not self._active:
                return

            try:
                with open(container_resolvconf_path, "rt") as f:
                    current_resolvconf = f.read()
            except Exception as e:
                self._log("Failed to read current resolv.conf:", e, "Retrying...")
                time.sleep(0.2)
                continue

            self._log("Current resolv.conf loaded")
            break

        if current_resolvconf.strip() == desired_resolvconf.strip():
            self._log("resolv.conf looks good already. Nothing to do...")
            return

        self._log("Updating resolv.conf...")
        for _ in range(10):  # TODO: maybe setup an inotify here...?
            # Keep overwriting the resolv.conf for a few times, to ensure that if docker decides to update it at the early lifecycle of the container, then it does not get reverted
            if not self._active:
                return

            try:
                fd = os.open(container_resolvconf_path, os.O_WRONLY | os.O_TRUNC)  # Python would use O_CREATE by default... I don't want the file to be created, only over-write it if it already exists
                with os.fdopen(fd, "w") as f:
                    f.write(desired_resolvconf)
            except Exception as e:
                # maybe the container is being deleted... in that case the active check at the beginning of the loop will return anyway.
                self._log("Error while over-writing resolv.conf:", e)
                time.sleep(0.5)
                continue

            time.sleep(1)

        self._log("resolv.conf updated!")


def load_config(fpath: str) -> ConfigParser:
    conf = ConfigParser()

    if not conf.read(fpath):
        raise Exception("Failed to read config: " + fpath)

    print("loaded config from", fpath)
    return conf


def load_list(list_type: str, conf_dir: str) -> set[str]:
    """
    Loads a list of elements from <conf_dir>/<list_type> and <conf_dir>/<list_type>.d/*
    It returns a set, so there are no duplicates
    """
    elements = []

    files = [os.path.join(conf_dir, list_type)]
    try:
        for fname in os.listdir(os.path.join(conf_dir, f"{list_type}.d")):
            files.append(
                os.path.join(conf_dir, f"{list_type}.d", fname)
            )
    except FileNotFoundError:
        # type.d does not exist... ignore
        pass

    for fname in files:
        try:
            with open(fname, "rt") as f:
                elements.extend(l.strip() for l in f.readlines())
            print(f"loaded {list_type} from {fname}")
        except FileNotFoundError:
            print(f"ignored {fname}: not found")
        except IsADirectoryError:
            print(f"ignored {fname}: is a directory")

    elements = set(elements)
    print(f"{list_type} from config file(s):", ', '.join(elements))
    return elements


def main():
    # Read config
    conf_dir = sys.argv[1]
    conf = load_config(os.path.join(conf_dir, "config"))
    host_resolvconf_path = conf.get("config", "host_resolvconf", fallback="/etc/resolv.conf")

    if not os.path.isfile(host_resolvconf_path):
        print(host_resolvconf_path, "is not a file!")
        return

    print("Will use resolv.conf:", host_resolvconf_path)

    if conf.getboolean("config", "use_static_nets", fallback=True):
        static_nets = load_list('nets', conf_dir)
        print("Static nets enabled: Will match net names to configured nets")
    else:
        static_nets = set()

    if conf.getboolean("config", "use_static_containers", fallback=True):
        static_containers = load_list('containers', conf_dir)
        print("Static containers enabled: Will match container names to configured containers")
    else:
        static_containers = set()

    use_net_labels = conf.getboolean("config", "use_net_labels", fallback=True)
    if use_net_labels:
        print("Net labels enabled: Will match net labels to", LABEL)

    use_container_labels = conf.getboolean("config", "use_container_labels", fallback=False)  # Don't enable by default because of the security implications
    if use_container_labels:
        print("Container labels enabled: Will match container labels to", LABEL)
        print("WARNING: container labels can be configured build time! Only enable this if you know what you are doing!")

    # Create a short-hand for creating pre-configured threads
    def new_thread(container_id: str) -> FixerThread:
        return FixerThread(os.path.join(DOCKER_CONTAINERS_DIR, container_id), container_id, static_nets, static_containers, use_net_labels, use_container_labels, host_resolvconf_path)

    # Set up the table to track threads
    threads: dict[str, FixerThread] = {}  # container_id <-> thread

    def cleanup_threads():
        to_delete = []
        for container_id, thread in threads.items():
            if not thread.is_alive():
                to_delete.append(container_id)

        for container_id in to_delete:
            del threads[container_id]

    # Set up little debug helpers
    def dump_threads(signum, frame):
        print(threads)

    def clean_and_dump_threads(signum, frame):
        cleanup_threads()
        print(threads)

    signal.signal(signal.SIGUSR1, dump_threads)
    signal.signal(signal.SIGUSR2, clean_and_dump_threads)

    # And now, let's start the show!

    # setup inotify First, it starts watching and we'll get the events later after the first-time scan.
    # This is to prevent leaving a gap after the os.listdir and before intofity setup
    i = inotify.adapters.Inotify()

    # In my investigation, I've only seen IN_CREATE and IN_DELETE triggered by container folders, but let's play safe and prepare for all possibilities
    i.add_watch(DOCKER_CONTAINERS_DIR, inotify.constants.IN_CREATE | inotify.constants.IN_DELETE | inotify.constants.IN_DELETE_SELF | inotify.constants.IN_MOVED_TO | inotify.constants.IN_MOVED_FROM | inotify.constants.IN_ONLYDIR)

    # do a first-time scan
    for container_id in os.listdir(DOCKER_CONTAINERS_DIR):
        print("Checking existing container:", container_id)
        t = new_thread(container_id)
        threads[container_id] = t
        t.start()

    print("Waiting for events...")
    for _, type_names, _, container_id in i.event_gen(yield_nones=False):
        # First, Do a little cleanup (so we are not holding references to stopped threads)
        cleanup_threads()

        # Then Handle the event (if it was triggered for a directory...)
        if 'IN_ISDIR' not in type_names:
            continue

        if any_in(['IN_CREATE', 'IN_MOVED_TO'], type_names):
            print("New container creation detected:", container_id)
            if container_id not in threads:  # This CAN actually happen, if the container is started AFTER the inotify setup but BEFORE the os.listdir call above.
                t = new_thread(container_id)
                threads[container_id] = t
                t.start()

        elif any_in(['IN_DELETE', 'IN_DELETE_SELF', 'IN_MOVED_FROM'], type_names):
            print("Container deletion detected:", container_id)
            if container_id in threads:
                threads[container_id].cancel()
                del threads[container_id]

        else:
            print("ignoring unrecognized event type:", type_names)


if __name__ == "__main__":
    main()
