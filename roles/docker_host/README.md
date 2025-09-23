# Docker Host

This role can be used by all roles that require docker stuff to be installed.
It installs and configure docker to be similar on all hosts.

**NOTE:** docker may set it's own iptables and nftables rules which would mess other nftables/iptables rules... as for now, you should fix this manually
