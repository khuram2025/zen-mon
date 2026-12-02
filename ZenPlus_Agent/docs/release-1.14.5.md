# ZenPlus Agent 1.14.5

Linux service and volume readings. No Windows behaviour changes; Windows
installers stay at 1.14.4 until a release needs new Windows code.

Services. An enabled systemd unit that is inactive by design is no longer
reported as `stopped`:

- `exited`: a oneshot job (Type=oneshot) that ended successfully, or has not
  been asked to run this boot (grub-common, e2scrub_reap, cloud-init-local).
- `skipped`: systemd checked the unit's start conditions this boot and they
  were not met (thermald on a virtual machine, networkd-dispatcher).

A daemon an operator stopped, a daemon that never started (for example after
a failed dependency), a RemainAfterExit oneshot that was active and then
stopped (ufw), and a unit whose last run failed keep `stopped`/`failed`. The
appliance counts neither new state as an automatic service that stopped; a
"Service stopped" rule that names the unit still fires on it.

Volumes. Pseudo filesystems (sysfs, proc, tmpfs, cgroup, nsfs, overlay,
squashfs snap images…), mounts inside kernel and container trees (/proc,
/sys, /dev, /run/docker, /var/lib/docker, /snap…) and mounts without capacity
are left out of the filesystem readings and inventory. Network filesystems
(NFS, CIFS, sshfs) stay.
