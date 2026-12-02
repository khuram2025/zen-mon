package collectors

import "testing"

// The mounts of an Ubuntu 24.04 appliance with Docker and snaps (findmnt).
func TestSkipFilesystemKeepsOnlyVolumesAnOperatorManages(t *testing.T) {
	const gb = 1 << 30
	keep := []struct{ fs, mount string }{
		{"ext4", "/"}, {"ext4", "/boot"}, {"xfs", "/data"}, {"vfat", "/boot/efi"},
		{"nfs4", "/mnt/backup"}, {"cifs", "/mnt/share"}, {"fuse.sshfs", "/mnt/remote"},
		{"NTFS", "C:\\"}, {"ReFS", "D:\\"},
	}
	for _, m := range keep {
		if skipFilesystem(m.fs, m.mount, 100*gb) {
			t.Errorf("%s %s was left out", m.fs, m.mount)
		}
	}
	skip := []struct{ fs, mount string }{
		{"sysfs", "/sys"}, {"proc", "/proc"}, {"devtmpfs", "/dev"}, {"tmpfs", "/run"},
		{"tmpfs", "/dev/shm"}, {"cgroup2", "/sys/fs/cgroup"}, {"autofs", "/proc/sys/fs/binfmt_misc"},
		{"binfmt_misc", "/proc/sys/fs/binfmt_misc"}, {"hugetlbfs", "/dev/hugepages"},
		{"squashfs", "/snap/core24/2124"}, {"nsfs", "/run/docker/netns/default"},
		{"overlay", "/var/lib/docker/rootfs/overlayfs/94db32fd"}, {"tmpfs", "/run/user/1000"},
		// A bind or a real type inside a kernel or container tree.
		{"ext4", "/var/lib/docker/volumes/x"}, {"ext4", "/run/credentials/foo"},
	}
	for _, m := range skip {
		if !skipFilesystem(m.fs, m.mount, 100*gb) {
			t.Errorf("%s %s was listed as a volume", m.fs, m.mount)
		}
	}
	if !skipFilesystem("ext4", "/mnt/empty", 0) {
		t.Error("a mount without capacity was listed")
	}
	if skipFilesystem("ext4", "/snapshots", 100*gb) || skipFilesystem("ext4", "/devdata", 100*gb) {
		t.Error("a prefix matched a sibling directory name")
	}
}
