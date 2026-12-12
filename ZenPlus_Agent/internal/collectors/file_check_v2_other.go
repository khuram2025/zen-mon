//go:build !windows

package collectors

import "os"

func listDirectory(f *os.File) ([]dirEntry, error) {
	entries, err := f.ReadDir(-1)
	if err != nil {
		return nil, err
	}
	out := make([]dirEntry, 0, len(entries))
	for _, e := range entries {
		out = append(out, dirEntry{name: e.Name(), reparse: e.Type()&os.ModeSymlink != 0})
	}
	return out, nil
}

func checkRegistryKey(_, _, _ string, r *RegistryResult) {
	r.State, r.Reason = FileCouldNotCheck, "the registry exists on Windows only"
}
