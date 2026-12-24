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
        self.m.save_state = lambda s, remembered=None: None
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

    def test_edit_during_publish_remains_pending(self):
        from unittest.mock import patch, Mock
        m = self.m
        old = {"": ("", True, "root", 0), "index.md": ("index.md", False, "v1", 0)}
        new = {**old, "index.md": ("index.md", False, "v2", 1)}
        m.listing = Mock(side_effect=[old, new])
        m.load_state = dict
        m.check_fokus = Mock()
        m.save_state = Mock()
        m.open_write_link = lambda: None
        m.dav = Fake({"index.md": (b"First version", "v1")})
        with tempfile.TemporaryDirectory() as tmp, patch.object(m.tempfile, "mkdtemp", return_value=tmp), \
                patch.dict(os.environ, MOSS_PUBLIC_JSON="{}", MOSS_SECRET_KEY="test"), \
                patch.object(m.subprocess, "run", return_value=Mock(returncode=0, stdout="", stderr="")):
            m.main()
        m.check_fokus.assert_called_once()
        self.assertEqual(m.save_state.call_args.args[0]["published"], m.fingerprint({"index.md": old["index.md"]}, False))

    def test_a_moved_submission_is_published_as_a_record(self):
        from unittest.mock import patch, Mock
        m = load("fokus-review")
        moved = "en/Spenden/Group/2026-12-22-form-4507.md"
        entry = ('---\nart: "new"\norganisation: "Club <b>[x]</b>"\nquelle: "https://example.org/"\n'
                 'spendenlink: "javascript:alert(1)"\niban: "DE00 TEST"\npseudonym: "INTERN4507"\nentry: 2\n---\n').encode()
        inbox, config = "Eingang/Spenden/x.md", b'[forms.melden]\ninbox = "Eingang"\n'
        listed = {"": ("", True, "root", 0), **{k: (k, False, k, 0) for k in ("index.md", moved, inbox, ".moss/config.toml")}}
        m.listing = Mock(side_effect=[listed, listed])
        m.load_state, m.save_state, m.open_write_link = dict, Mock(), lambda: None
        m.receive = Mock(return_value=None)
        m.dav = Fake({"index.md": (b"Home", "i"), moved: (entry, "s"), inbox: (entry, "e"), ".moss/config.toml": (config, "c")})
        built = {}
        def moss(args, **kw):
            if "deploy" in args:
                out = pathlib.Path(args[args.index("deploy") + 1])
                built.update((str(p.relative_to(out)), p.read_text()) for p in out.rglob("*.md"))
            return Mock(returncode=0, stdout="", stderr="")
        with tempfile.TemporaryDirectory() as tmp, patch.object(m.tempfile, "mkdtemp", return_value=tmp), \
                patch.dict(os.environ, MOSS_PUBLIC_JSON="{}", MOSS_SECRET_KEY="test"), \
                patch.object(m.subprocess, "run", side_effect=moss):
            m.main()
        page = built.pop("en/Spenden/Group/form-4507.md")
        # moss leaves the inbox out of the site (`[forms] inbox`); the copy keeps it exactly as filed
        self.assertEqual(built.pop(inbox), entry.decode())
        self.assertEqual(set(built), {"index.md"})
        self.assertIn("### [Club &lt;b&gt;&#91;x&#93;&lt;/b&gt;](<https://example.org/>)", page)
        self.assertIn("order: 1002", page)
        self.assertIn("IBAN: DE00 TEST", page)
        self.assertNotIn("javascript", page)
        self.assertNotIn("INTERN4507", page)

    def test_visitor_text_in_a_record_stays_text(self):
        m = load("fokus-review")
        entry = ('---\norganisation: "A\\n### Big [x](javascript:alert(1))"\nquelle: "ftp://example.org/"\n'
                 'spendenlink: "data:text/html,hi"\nbeschreibung: "<script>x</script>"\nentry: 1\n---\n').encode()
        page = m.as_records({"Spenden/G/a.md": entry}, ())["Spenden/G/a.md"].decode()
        self.assertEqual(page.count("\n###"), 1)
        self.assertIn("### A ### Big &#91;x&#93;(javascript:alert(1))\n", page)
        for gone in ("ftp:", "data:", "<script>", "](<"):
            self.assertNotIn(gone, page)
        self.assertIn('title: "A ### Big [x](javascript:alert(1))"', page)
        numeric = m.as_records({"Spenden/G/b.md": b"---\norganisation: 42\n---\n"}, ())["Spenden/G/b.md"]
        self.assertIn(b'title: "42"', numeric)

    def test_an_inbox_entry_is_never_made_a_record_even_in_a_category_named_like_it(self):
        m = load("fokus-review")
        entry = b'---\norganisation: "A"\nentry: 1\n---\n'
        want = {"Eingang/a.md": entry, "Eingang/Zur\u00fcckgestellt/b.md": entry, "Spenden/c.md": entry}
        self.assertEqual(m.as_records(want, ("Eingang", "Eingang/Zur\u00fcckgestellt", "Spenden")), want)
        self.assertNotEqual(m.as_records(want, ("Eingang",))["Spenden/c.md"], entry)

    def test_missing_or_empty_translated_list_stops_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for lang in ("", "en", "es", "fr"):
                for tab in ("", "netzwerke"):
                    page = root / lang / tab / "index.html"
                    page.parent.mkdir(parents=True, exist_ok=True)
                    page.write_text('<main><h2>Group</h2><a href="https://example.org">One</a></main>')
            self.m.check_lists(root)
            page.write_text("<main>Empty</main>")
            with self.assertRaisesRegex(SystemExit, "fr/netzwerke"):
                self.m.check_lists(root)
            page.unlink()
            with self.assertRaisesRegex(SystemExit, "fr/netzwerke"):
                self.m.check_lists(root)

    def test_dry_run_saves_nothing(self):
        m = load("fokus-lsa", "--dry-run")
        m.dav = fake = Fake()
        m.save_state({"a": 1}, b"x")
        self.assertEqual(fake.puts, [])


class OstUnchanged(unittest.TestCase):
    def test_ost_rows_stay_filtered_with_private_memory_and_accept_stale(self):
        for which in ("live", "test"):
            m = load(which)
            self.assertFalse(m.WHOLE)
            self.assertIn("--accept-stale-content", m.deploy_args("/o", False))
            self.assertEqual(m.deploy_args("/o", True)[-1], "--dry-run")
            self.assertFalse(m.read_it(m.P(".hidden/a.md")))
            self.assertFalse(m.read_it(m.P("notes.txt")))

    def test_ost_pages_still_carry_remembered_uids_and_strip_guest_pages(self):
        m = load("live")
        want = m.pages({"footer.md": b"---\ntitle: F\n---\nx\n"}, {"footer.md": "abcd1234"})
        self.assertIn(b"uid: abcd1234", want["footer.md"])
        want = m.pages({"Geheimtipps/a.md": b"<b>hi</b>"}, {})
        self.assertNotIn(b"<b>", want["Geheimtipps/a.md"])

    def test_only_a_whole_folder_row_is_whole(self):
        self.assertTrue(load("fokus-lsa").WHOLE)


class WriteLinkGuard(unittest.TestCase):
    def guard(self, shares, owner):
        from unittest.mock import patch
        m = load("fokus-review")
        reply = io.BytesIO(json.dumps({"ocs": {"data": shares}}).encode())
        reply.__enter__, reply.__exit__ = lambda: reply, lambda *a: None
        xml = (f'<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:response><d:propstat><d:prop>'
               f'<oc:owner-id>{owner}</oc:owner-id></d:prop></d:propstat></d:response></d:multistatus>').encode()
        m.dav = lambda *a, **k: (207, xml)
        with patch.object(m.urllib.request, "urlopen", lambda *a, **k: reply):
            return m.open_write_link()

    def test_an_owner_with_no_shares_may_publish(self):
        self.assertIsNone(self.guard([], "u"))

    def test_someone_else_who_sees_no_share_holds(self):
        self.assertIn("cannot see", self.guard([], "grit"))

    def test_an_unreadable_owner_reply_holds(self):
        self.assertIn("cannot see", self.guard([], "<"))

    def test_a_writable_public_link_holds_even_for_the_owner(self):
        self.assertIn("public link", self.guard([{"share_type": 3, "permissions": 15, "id": 9, "uid_file_owner": "u"}], "u"))


if __name__ == "__main__":
    unittest.main()
