package core

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestSnapDatastores(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("SNAP_COMMON", dir)

	// Missing file defaults to bundled/bundled.
	got := SnapDatastores()
	if got.MariaDB != "bundled" || got.Redis != "bundled" {
		t.Fatalf("missing file: got %+v, want bundled/bundled", got)
	}

	content := strings.Join([]string{
		"VYBENCH_MARIADB=external",
		"VYBENCH_REDIS=external",
		"VYBENCH_DB_HOST=db.internal",
		"VYBENCH_DB_PORT=3307",
		"VYBENCH_REDIS_CACHE_URL=redis://cache.internal:6379/0",
		"VYBENCH_REDIS_QUEUE_URL=redis://queue.internal:6379/1",
	}, "\n") + "\n"
	if err := os.WriteFile(filepath.Join(dir, "datastores.env"), []byte(content), 0o640); err != nil {
		t.Fatal(err)
	}
	got = SnapDatastores()
	if got.MariaDB != "external" || got.Redis != "external" ||
		got.DBHost != "db.internal" || got.DBPort != 3307 ||
		got.RedisCacheURL != "redis://cache.internal:6379/0" ||
		got.RedisQueueURL != "redis://queue.internal:6379/1" {
		t.Fatalf("external parse: got %+v", got)
	}

	// Malformed provider/port falls back safely.
	bad := "VYBENCH_MARIADB=bogus\nVYBENCH_REDIS=none\nVYBENCH_DB_PORT=99999\n"
	if err := os.WriteFile(filepath.Join(dir, "datastores.env"), []byte(bad), 0o640); err != nil {
		t.Fatal(err)
	}
	got = SnapDatastores()
	if got.MariaDB != "bundled" || got.Redis != "none" || got.DBPort != 0 {
		t.Fatalf("malformed parse: got %+v", got)
	}
}

func TestDatabaseStatusAndStartStepsSnapProviders(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("SNAP", dir)
	t.Setenv("SNAP_COMMON", dir)
	t.Setenv("SNAP_INSTANCE_NAME", "vybench")

	if err := os.WriteFile(filepath.Join(dir, "datastores.env"),
		[]byte("VYBENCH_MARIADB=none\nVYBENCH_REDIS=bundled\n"), 0o640); err != nil {
		t.Fatal(err)
	}
	up, reason := DatabaseStatus("", "mariadb")
	if up || !strings.Contains(reason, "mariadb.provider=none") {
		t.Fatalf("mariadb=none: got (%v, %q)", up, reason)
	}

	sup := &Supervisor{platform: PlatformSnap, name: "vybench"}
	if _, err := sup.StartDatabaseSteps("", "mariadb"); err == nil || !strings.Contains(err.Error(), "mariadb.provider=none") {
		t.Fatalf("StartDatabaseSteps(mariadb=none): got %v", err)
	}
	if _, err := sup.StartDatabaseSteps("", "postgres"); err == nil || !strings.Contains(err.Error(), "external") {
		t.Fatalf("StartDatabaseSteps(postgres on snap): got %v", err)
	}

	if err := os.WriteFile(filepath.Join(dir, "datastores.env"),
		[]byte("VYBENCH_MARIADB=external\nVYBENCH_DB_HOST=db.internal\nVYBENCH_REDIS=bundled\n"), 0o640); err != nil {
		t.Fatal(err)
	}
	steps, err := sup.StartDatabaseSteps("", "mariadb")
	if err != nil {
		t.Fatalf("StartDatabaseSteps(mariadb=external): %v", err)
	}
	if len(steps) != 1 || steps[0].Cmd != nil {
		t.Fatalf("external MariaDB should only wait, not call snapctl start: got %+v", steps)
	}
}

func TestDoctorCheckDBRootSnapProviders(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("SNAP", dir)
	t.Setenv("SNAP_COMMON", dir)
	t.Setenv("SNAP_INSTANCE_NAME", "vybench")

	bench := filepath.Join(dir, "bench")
	if err := os.MkdirAll(filepath.Join(bench, "sites"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bench, "sites", "common_site_config.json"),
		[]byte(`{"db_type":"mariadb","db_host":"db.internal","db_port":3307}`), 0o660); err != nil {
		t.Fatal(err)
	}

	// External MariaDB + disabled Redis: MariaDB is OK, Redis warns.
	if err := os.WriteFile(filepath.Join(dir, "datastores.env"),
		[]byte("VYBENCH_MARIADB=external\nVYBENCH_DB_HOST=db.internal\nVYBENCH_DB_PORT=3307\nVYBENCH_REDIS=none\n"), 0o640); err != nil {
		t.Fatal(err)
	}
	r := &Report{}
	checkDBRoot(bench, r)
	var sawExtOK, sawRedisWarn bool
	for _, f := range r.Findings {
		if f.Severity == SevOK && strings.Contains(f.Title, "external MariaDB configured (db.internal:3307)") {
			sawExtOK = true
		}
		if f.Severity == SevWarn && strings.Contains(f.Title, "redis.provider=none") {
			sawRedisWarn = true
		}
		if strings.Contains(f.Title, "root password cannot be found") {
			t.Fatalf("unexpected bundled root password warning in external mode: %+v", f)
		}
	}
	if !sawExtOK || !sawRedisWarn {
		t.Fatalf("expected external OK and redis=none warn, got %+v", r.Findings)
	}

	// Disabled MariaDB warns with mariadb.provider=none.
	if err := os.WriteFile(filepath.Join(dir, "datastores.env"),
		[]byte("VYBENCH_MARIADB=none\nVYBENCH_REDIS=bundled\n"), 0o640); err != nil {
		t.Fatal(err)
	}
	r2 := &Report{}
	checkDBRoot(bench, r2)
	if len(r2.Findings) != 1 || r2.Findings[0].Severity != SevWarn || !strings.Contains(r2.Findings[0].Title, "mariadb.provider=none") {
		t.Fatalf("expected single mariadb=none warn, got %+v", r2.Findings)
	}
}
