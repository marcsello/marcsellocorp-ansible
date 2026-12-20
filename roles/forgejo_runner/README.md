# Forgejo runner

This role simply sets up the docker runner for forgejo: <https://forgejo.org/docs/v17.0/admin/actions/installation/docker/>

Depends on the `docker_host` role.

Required `docker_host_install_resolver_fixer_daemon` to be set true.

**TODO**: This has been made on similar principles than the drone_runner... but really it should use docker-in-docker for the jobs as well...
