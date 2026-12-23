"""python3 -B -m unittest discover -s tests   (no network: dav is replaced)"""
import importlib.util, io, json, os, pathlib, sys, tarfile, tempfile, unittest

SRC = pathlib.Path(__file__).resolve().parent.parent / "publish.py"
os.environ.update(NC_URL="https://nc.invalid", NC_USER="u", NC_PASSWORD="p")


def load(which, *flags):
    sys.argv = ["publish.py", which, *flags]
    spec = importlib.util.spec_from_file_location(f"publish_{which}", SRC)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def record(at):
    return json.dumps({"published_at": at}).encode()


class Fake:
    """A folder that answers dav(): files {path: (bytes, etag)}, and queued 412s for chosen PUTs."""
    def __init__(self, files=None, refuse=None):
        self.files, self.refuse, self.puts = dict(files or {}), dict(refuse or {}), []

    def __call__(self, method, path, data=None, headers=None):
        key = path.split("/", 1)[1] if "/" in path else path
        headers = headers or {}
        if method == "PUT":
            self.puts.append((key, data, headers))
            if self.refuse.get(key):
                code, after = self.refuse[key].pop(0)
                if after:
                    self.files[key] = after
                return code, b""
            self.files[key] = (data, f'"v{len(self.puts)}"')
            return 201, b""
        if method == "GET":
            return (200, self.files[key][0]) if key in self.files else (404, b"")
        if method == "PROPFIND":
            tag = self.files[key][1] if key in self.files else None
            return (207, f'<d:multistatus xmlns:d="DAV:"><d:response><d:propstat><d:prop><d:getetag>{tag}</d:getetag>'
                         '</d:prop></d:propstat></d:response></d:multistatus>'.encode()) if tag else (404, b"")
        return 201, b""


class Whole(unittest.TestCase):
    def setUp(self):
        self.m = load("fokus-lsa")
        self.rec = ".moss/deploy/records/moss-1.json"

    def test_copy_is_the_folder_minus_what_moss_keeps_per_computer(self):
        keep = ["index.md", ".moss/config.toml", ".moss/deploy/records/moss-1.json", "pics/a.svg", ".moss/cache/x"]
        drop = [".moss/build.nosync/a", ".moss/identity/secret-key", ".moss/keys/k", "Icon\r"]
        self.assertTrue(all(self.m.copied(p) for p in keep))
        self.assertFalse(any(self.m.copied(p) for p in drop))

    def test_write_back_is_moss_written_dot_moss_paths_whose_bytes_changed(self):
        before = {".moss/state.toml": b"a", ".moss/deploy/records/moss-1.json": b"r1", ".moss/data/x.jsonl": b"1"}
        after = {**before, ".moss/deploy/records/moss-1.json": b"r2", ".moss/data/new.jsonl": b"n"}
        self.assertEqual(sorted(self.m.changed(before, after)), [".moss/data/new.jsonl", self.rec])
        self.assertTrue(self.m.written_by_moss(".moss/state.toml"))
        for never in ["a.md", ".moss/config.toml", ".moss/identity/public.json", ".moss/keys/k", ".moss/build.nosync/x",
                      ".moss/data/notes.md"]:
            self.assertFalse(self.m.written_by_moss(never), never)

    def test_snapshot_reads_only_the_written_paths(self):
        with tempfile.TemporaryDirectory() as d:
            out = pathlib.Path(d)
            for rel in [".moss/state.toml", ".moss/config.toml", ".moss/identity/secret-key", "page.md"]:
                (out / rel).parent.mkdir(parents=True, exist_ok=True)
                (out / rel).write_bytes(b"x")
            self.assertEqual(list(self.m.snapshot(out)), [".moss/state.toml"])

    def test_write_back_puts_with_if_match_and_new_files_only_where_nothing_is(self):
        fake = self.m.dav = Fake()
        self.m.write_back({".moss/state.toml": b"s", ".moss/data/n.jsonl": b"n"}, {".moss/state.toml": '"e1"'}, {})
        heads = {k: h for k, _, h in fake.puts}
        self.assertEqual(heads[".moss/state.toml"], {"If-Match": '"e1"'})
        self.assertEqual(heads[".moss/data/n.jsonl"], {"If-None-Match": "*"})

    def test_a_changed_file_other_than_the_record_is_left_alone(self):
        fake = self.m.dav = Fake(refuse={".moss/state.toml": [(412, None)], ".moss/data/a": [(423, None)]})
        self.m.write_back({".moss/state.toml": b"s", ".moss/data/a": b"a"}, {".moss/state.toml": '"e"', ".moss/data/a": '"f"'}, {})
        self.assertEqual(len(fake.puts), 2)

    def test_record_412_keeps_the_newer_published_at_from_the_folder(self):
        newer = (record("2026-12-14T10:00:00Z"), '"theirs"')
        fake = self.m.dav = Fake({self.rec: (record("2026-12-13T10:00:00Z"), '"old"')}, {self.rec: [(412, newer)]})
        self.m.write_back({self.rec: record("2026-12-14T09:00:00Z")}, {self.rec: '"old"'}, {})
        self.assertEqual(fake.files[self.rec], newer)
        self.assertEqual(len(fake.puts), 1)

    def test_record_412_with_our_record_newer_is_written_over_the_fresh_etag(self):
        theirs = (record("2026-12-14T08:00:00Z"), '"theirs"')
        ours = record("2026-12-14T09:00:00Z")
        fake = self.m.dav = Fake({self.rec: (b"", '"old"')}, {self.rec: [(412, theirs)]})
        self.m.write_back({self.rec: ours}, {self.rec: '"old"'}, {})
        self.assertEqual(fake.files[self.rec][0], ours)
        self.assertEqual(fake.puts[-1][2], {"If-Match": '"theirs"'})

    def test_record_that_cannot_be_settled_fails_the_run(self):
        garbage = (b"not json", '"g"')
        self.m.dav = Fake({self.rec: garbage}, {self.rec: [(412, garbage)]})
        with self.assertRaises(SystemExit) as e:
            self.m.write_back({self.rec: record("2026-12-14T09:00:00Z")}, {self.rec: '"old"'}, {})
        self.assertIn("::error::", str(e.exception))

    def test_record_that_keeps_changing_fails_the_run(self):
        flip = [(412, (record("2026-12-14T08:00:00Z"), f'"t{i}"')) for i in range(6)]
        self.m.dav = Fake({self.rec: (record("2026-12-14T08:00:00Z"), '"o"')}, {self.rec: flip})
        with self.assertRaises(SystemExit):
            self.m.write_back({self.rec: record("2026-12-14T09:00:00Z")}, {self.rec: '"o"'}, {})

    def test_a_record_that_could_not_be_put_is_owed_and_put_first_by_the_next_run(self):
        state = {}
        self.m.dav = Fake({self.rec: (record("2026-12-14T08:00:00Z"), '"o"')}, {self.rec: [(500, None)]})
        self.m.save_state = lambda s: None
        with self.assertRaises(SystemExit) as e:
            self.m.write_back({self.rec: record("2026-12-14T09:00:00Z")}, {self.rec: '"o"'}, state)
        self.assertIn("::error::", str(e.exception))
        self.assertEqual(list(state["owed"]), [self.rec])
        self.m.pay_owed(state)
        self.assertEqual(self.m.dav.files[self.rec][0], record("2026-12-14T09:00:00Z"))
        self.assertNotIn("owed", state)

    def test_a_failed_write_is_red(self):
        self.m.dav = lambda *a, **k: (507, b"")
        with self.assertRaises(SystemExit):
            self.m.write_back({".moss/state.toml": b"s"}, {}, {})

    def test_seed_takes_only_the_record_state_and_data_never_a_page_or_uids(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for name in ["uids.json", ".moss/state.toml", ".moss/deploy/records/moss-1.json", ".moss/data/a.jsonl",
                         ".moss/config.toml", "page.md"]:
                info = tarfile.TarInfo(name); info.size = 1
                t.addfile(info, io.BytesIO(b"x"))
        self.assertEqual(sorted(self.m.seed_files(buf.getvalue())),
                         [".moss/data/a.jsonl", self.rec, ".moss/state.toml"])

    def test_deploy_keeps_the_stale_copy_guard_and_never_overwrites_newer(self):
        args = self.m.deploy_args("/o", False)
        self.assertNotIn("--accept-stale-content", args)
        self.assertNotIn("--overwrite-newer", args)
        self.assertIn("--dry-run", self.m.deploy_args("/o", True))

    def test_moss_is_pinned_in_one_place(self):
        self.assertEqual(self.m.MOSS[-1], f"@symbiosis-lab/moss@{self.m.MOSS_VERSION}")

    def test_dry_run_saves_nothing(self):
        m = load("fokus-lsa", "--dry-run")
        m.dav = fake = Fake()
        m.save_state({"a": 1})
        self.assertEqual(fake.puts, [])


HOSTILE = b"""---
layout: evil
---
<script>alert(1)</script> <img src=x onerror=alert(1)> [x](javascript:alert(1))
:::moss-hero
![[geheim.png]] {{ secret }}
"""
GUARDED = b'[build]\nplain = ["Geschenke"]\nguest = ["Geheimtipps"]\n'


class Ost(unittest.TestCase):
    """The gift guide, whose Geheimtipps folder anyone may write in."""

    def run_main(self, config, remembered=None):
        """One run over a folder with a hostile visitor page: ({path: bytes} moss was given or None, state, fake)."""
        m = load("test", "--now")
        given = []
        files = {"Ost, du Fröhliche.md": b"home", ".moss/config.toml": config, "Geheimtipps/tip.md": HOSTILE,
                 "Geheimtipps/huge.mov": b"x", ".moss/identity/secret-key": b"never read"}
        fake = Fake({k: (v, '"e"') for k, v in files.items()})
        if remembered:
            fake.files["ost-du-froehliche-staging/moss.tar.gz"] = (remembered, '"t"')
        m.dav = fake
        m.open_write_link = lambda: None
        m.listing = lambda: {"": ("", True, "", 0), "Geheimtipps": ("Geheimtipps", True, "", 0),
                             **{k: (k, False, v[1], 0) for k, v in fake.files.items() if not k.startswith("ost-du-froehliche-staging/")}}

        def moss(args, **kw):
            if "deploy" in args:
                out = pathlib.Path(args[args.index("deploy") + 1])
                given.append({f.relative_to(out).as_posix(): f.read_bytes() for f in out.rglob("*") if f.is_file()})
                rec = out / ".moss/deploy/records/moss-1.json"
                rec.parent.mkdir(parents=True, exist_ok=True)
                rec.write_bytes(record("2026-12-23T09:00:00Z"))
            return type("Run", (), dict(stdout="Published 1 page", stderr="", returncode=0))
        m.subprocess = type("S", (), dict(run=staticmethod(moss), DEVNULL=None))
        os.environ.update(MOSS_PUBLIC_JSON="{}", MOSS_SECRET_KEY="k")
        try:
            m.main()
        except SystemExit as e:
            return given, str(e), fake
        return given, None, fake

    def test_a_visitors_page_reaches_moss_as_written_and_only_pages_are_taken(self):
        given, error, fake = self.run_main(GUARDED)
        self.assertIsNone(error)
        self.assertEqual(given[0]["Geheimtipps/tip.md"], HOSTILE)
        self.assertNotIn("Geheimtipps/huge.mov", given[0])
        self.assertIn(".moss/deploy/records/moss-1.json", fake.files)
        self.assertEqual(fake.files["Geheimtipps/tip.md"][0], HOSTILE)

    def test_the_first_run_moves_the_earlier_record_into_the_folder(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for name in ["uids.json", ".moss/deploy/records/old.json"]:
                info = tarfile.TarInfo(name); info.size = 1
                t.addfile(info, io.BytesIO(b"x"))
        given, error, fake = self.run_main(GUARDED, buf.getvalue())
        self.assertIsNone(error)
        self.assertEqual(given[0][".moss/deploy/records/old.json"], b"x")
        self.assertEqual(fake.files[".moss/deploy/records/old.json"][0], b"x")
        self.assertNotIn("uids.json", fake.files)

    def test_nothing_is_published_while_the_config_does_not_guard_visitors_pages(self):
        for config in (b"", b'[build]\nguest = ["Geheimtipps"]\n', b'[build]\nplain = ["Geschenke"]\n', b"not toml ["):
            given, error, _ = self.run_main(config)
            self.assertEqual(given, [], config)
            self.assertIn("Not published", error)

    def test_guest_rows_run_a_moss_that_knows_guest_folders(self):
        for which in ("live", "test"):
            m = load(which)
            self.assertEqual(m.MOSS_VERSION, "0.15.35")
            self.assertIn("--accept-stale-content", m.deploy_args("/o", False))
        self.assertEqual(load("fokus-lsa").MOSS_VERSION, "0.15.32")


if __name__ == "__main__":
    unittest.main()
