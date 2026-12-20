# Docker Host

This role can be used by all roles that require docker stuff to be installed.
It installs and configure docker to be similar on all hosts.

**NOTE:** docker may set it's own iptables and nftables rules which would mess other nftables/iptables rules... as for now, you should fix this manually

---

This role is also capable of installing a demon that kind-of fixes the effect of this issue: <https://github.com/moby/moby/issues/19474>

It's not a real fix, only a symptomatic treatment, the dns resolver will still be started by docker, but it won't be used, as the resolv.conf in the container will be overwritten with the host's.

Also there could be a few milliseconds at the start-up of the container, when the resolv.conf file is not yet fixed. Take this into consideration!

By default this is disabled, use `docker_host_install_resolver_fixer_daemon` to enable.
