package collectors

import "strings"

// pseudoFilesystemTypes hold no operator data: kernel interfaces, in-memory
// mounts, container layers and read-only images. Listing them as volumes
// showed fifteen 0 B rows on an Ubuntu server, and a squashfs snap image is
// always 100 % used, which would read as a full disk.
//
// Network filesystems (nfs, cifs, fuse.sshfs…) and real disks stay: that is
// why the collector asks gopsutil for every partition and filters here
// rather than using its "physical only" mode, which drops network mounts.
// Windows types (NTFS, ReFS, FAT32, exFAT) never match.
var pseudoFilesystemTypes = map[string]bool{
	"autofs": true, "binfmt_misc": true, "bpf": true, "cgroup": true, "cgroup2": true,
	"configfs": true, "debugfs": true, "devpts": true, "devtmpfs": true, "efivarfs": true,
	"fusectl": true, "fuse.lxcfs": true, "fuse.gvfsd-fuse": true, "fuse.portal": true,
	"hugetlbfs": true, "mqueue": true, "nsfs": true, "overlay": true, "aufs": true,
	"proc": true, "pstore": true, "ramfs": true, "rpc_pipefs": true, "securityfs": true,
	"selinuxfs": true, "squashfs": true, "erofs": true, "sysfs": true, "tmpfs": true,
	"tracefs": true, "iso9660": true, "udf": true, "nfsd": true,
}

// pseudoMountPrefixes are kernel and container runtime trees; anything
// mounted below them is not a volume an operator manages.
var pseudoMountPrefixes = []string{
	"/proc", "/sys", "/dev", "/run/docker", "/run/containerd", "/run/netns",
	"/run/user", "/run/credentials", "/var/lib/docker", "/var/lib/containers",
	"/var/lib/kubelet/pods", "/snap",
}

// skipFilesystem reports whether a mount is left out of the filesystem
// readings and inventory: a pseudo filesystem type, a mount inside a kernel
// or container tree, or one with no capacity at all.
func skipFilesystem(fsType, mount string, totalBytes uint64) bool {
	if totalBytes == 0 {
		return true
	}
	if pseudoFilesystemTypes[strings.ToLower(fsType)] {
		return true
	}
	for _, prefix := range pseudoMountPrefixes {
		if mount == prefix || strings.HasPrefix(mount, prefix+"/") {
			return true
		}
	}
	return false
}
