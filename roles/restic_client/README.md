# Restic client role

This role installs restic on the host and configures some automatic backups (in a very ellaborate way)

Running this role without defining any backups, only installs the restic binary. The binary is pulled directly from Github releases, because the one in the Debian repos is kinda outdated.

Currently only rest repo type is supported for backups

**This role have [Healthchecks](https://healthchecks.io/) support!**
