# deploy/release (Hubs Phase 6): nothing here is installed

- `dragonos-release`: the root wrapper for the box publish of one confirmed DragonOS tag (design section 5). One
  stdlib Python file. Install by hand as a copy: `install -o root -g root -m 0755 dragonos-release
  /usr/local/sbin/dragonos-release`. It reads `/etc/dragonos/release.conf` (owned by root, not writable by others): `repo=` the `<owner>/dragonos` the confirmation names, `orch_dir=` the root-owned deploy-repo checkout, `remote=` the DragonOS clone URL, and optional `stage=`, `src_dir=`, `setup=` (default `<orch_dir>/deploy/dragonos/dragonos-setup.sh`), `dragonos=` (default `/opt/dragonos/venv/bin/dragonos`, run as `user=` dragonos with `home=` (HOME, default `/home/dragonos`) and `config=` `/home/dragonos/.dragonos/config.yml` as DRAGONOS_CONFIG).
  Optional `log_dir=` (default `/var/log/dragonos-release`) holds `<tag>.setup.log`, the setup script's output (1 MiB kept; every line also goes to stderr). The deploy repository checkout and its setup script must be owned by root and closed to group and other writes; every command runs with a fixed PATH. Order: stop the desk, back up (a failed backup starts the old desk again), install, verify HEAD, start.
  `sudo dragonos-release --tag vX.Y.Z --dry-run` checks the confirmation and the preflight and changes nothing.
- `releases.conf`: the `dragonos.service` drop-in that lets serve write `/var/lib/dragonos/releases`.

The owner runs the tag push and `sudo dragonos-release --tag <tag>` after
confirming Publish on the card. The request command, the path unit, tag creation by serve and `release-setup.sh` are
not built in this version. The rollback text is a template that has never been run (O2). Every number (60 s wait,
N7; 64 KiB; 24 h) is proposed.
