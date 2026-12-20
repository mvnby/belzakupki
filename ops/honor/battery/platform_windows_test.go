package main

import (
	"bytes"
	"testing"

	"golang.org/x/sys/windows"
)

func TestDPAPI(t *testing.T) {
	raw := []byte("synthetic-test")
	sealed, err := protect(raw, true)
	if err != nil || bytes.Equal(sealed, raw) {
		t.Fatal("protection failed", err)
	}
	decoded, err := protect(sealed, false)
	if err != nil || !bytes.Equal(raw, decoded) {
		t.Fatal("restore failed", err)
	}
}
func TestACLFormat(t *testing.T) {
	for _, rights := range []string{"FRFX", "0x1301bf"} {
		sd, err := windows.SecurityDescriptorFromString(directoryACL("S-1-5-80-1234", rights))
		if err != nil || !sd.IsValid() {
			t.Fatal("invalid service ACL", err)
		}
	}
}
