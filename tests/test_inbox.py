"""Form entries reach the folder's inbox on every run (no network: dav, listing and moss are replaced)."""
import json, os, pathlib, tempfile, unittest
from unittest.mock import Mock, patch

from test_publish import Fake, load

CONFIG = b'[forms.beitrag]\ninbox = "Eingang"\nheld = "Zur\xc3\xbcckgestellt"\n'
ENTRY = b"---\nentry: 7\n---\nBody\n"


class Folder(Fake):
    """A Nextcloud folder that, like the real one, refuses a PUT with If-None-Match over an existing file."""
    def __call__(self, method, path, data=None, headers=None):
        key = path.split("/", 1)[1] if "/" in path else path
        if method == "PUT" and (headers or {}).get("If-None-Match") and key in self.files:
            self.puts.append((key, data, headers))
            return 412, b""
        return super().__call__(method, path, data, headers)


class Inbox(unittest.TestCase):
    def setUp(self):
        self.m = m = load("fokus-review")
        self.folder = m.dav = Folder({".moss/config.toml": (CONFIG, '"c"'), "index.md": (b"Home", '"i"')})
        self.hidden = set()  # files the listing has not seen yet
        self.pulled = {"Eingang/a.md": ENTRY}
        self.pulls = []
        self.state = {}
        m.listing = self.listing
        m.load_state = lambda: self.state
        m.save_state = lambda *a: None
        m.open_write_link = lambda: None

    def listing(self):
        found = {"": ("", True, "root", 0)}
        for key, (_, etag) in self.folder.files.items():
            if key not in self.hidden:
                found[key] = (key, False, etag, 0)
        return found

    def run_moss(self, args, **kw):
        if "pull" in args:
            out = pathlib.Path(args[-2])
            self.pulls.append(out)
            for rel, data in self.pulled.items():
                (out / rel).parent.mkdir(parents=True, exist_ok=True)
                (out / rel).write_bytes(data)
            (out / ".moss/data/forms").mkdir(parents=True, exist_ok=True)
            (out / ".moss/data/forms/-.csv").write_text("cursor")
        return Mock(returncode=0, stdout=json.dumps({"forms": len(self.pulled)}), stderr="")

    def run_unchanged(self):
        """One timer run on a folder whose site is up to date."""
        m = self.m
        files = {k: v for k, v in self.listing().items() if k and k != "Eingang/a.md"}
        self.state["published"] = m.fingerprint(files, False, ("Eingang", "Eingang/Zurückgestellt"))
        with tempfile.TemporaryDirectory() as tmp, patch.object(m.tempfile, "mkdtemp", return_value=tmp), \
                patch.dict(os.environ, MOSS_PUBLIC_JSON="{}", MOSS_SECRET_KEY="k"), \
                patch.object(m.subprocess, "run", side_effect=self.run_moss) as run:
            with self.assertRaises(SystemExit) as stop:
                m.main()
        self.assertFalse(any("deploy" in call.args[0] for call in run.call_args_list))
        return stop.exception.code

    def delivered(self):
        return [k for k, _, _ in self.folder.puts if k.startswith("Eingang/")]

    def test_a_new_submission_is_delivered_once_even_when_the_folder_is_unchanged(self):
        self.assertEqual(self.run_unchanged(), 0)
        self.assertEqual(self.folder.files["Eingang/a.md"][0], ENTRY)
        self.assertEqual(self.folder.puts[0][2], {"If-None-Match": "*"})
        self.assertIn(".moss/data/forms/delivered/7", self.folder.files)
        self.assertIn(".moss/data/forms/-.csv", self.folder.files)
        self.assertEqual(self.run_unchanged(), 0)  # moss hands the same entry again
        self.assertEqual((len(self.pulls), self.delivered()), (2, ["Eingang/a.md"]))

    def test_a_moved_page_does_not_come_back(self):
        self.run_unchanged()
        self.folder.files["Kuratiert/a.md"] = self.folder.files.pop("Eingang/a.md")
        self.run_unchanged()
        self.assertEqual(self.delivered(), ["Eingang/a.md"])
        self.assertNotIn("Eingang/a.md", self.folder.files)

    def test_an_edited_page_is_left_as_it_is(self):
        self.run_unchanged()
        self.folder.files["Eingang/a.md"] = (b"---\nentry: 7\n---\nEdited\n", '"e"')
        self.run_unchanged()
        self.assertEqual(self.folder.files["Eingang/a.md"][0], b"---\nentry: 7\n---\nEdited\n")
        self.assertEqual(self.delivered(), ["Eingang/a.md"])

    def test_an_existing_different_file_is_never_replaced_and_the_entry_is_pulled_again(self):
        self.folder.files["Eingang/a.md"] = (b"someone else's", '"x"')
        self.hidden = {"Eingang/a.md"}
        self.assertTrue(str(self.run_unchanged()).startswith("::error::"))
        self.assertEqual(self.folder.files["Eingang/a.md"][0], b"someone else's")
        self.assertNotIn(".moss/data/forms/delivered/7", self.folder.files)
        self.assertNotIn(".moss/data/forms/-.csv", self.folder.files)

    def test_an_entry_with_no_body_is_delivered(self):
        self.pulled = {"Eingang/a.md": b'---\norganisation: "A"\nentry: 7\n---\n'}
        self.assertEqual(self.run_unchanged(), 0)
        self.assertEqual(self.delivered(), ["Eingang/a.md"])

    def test_a_stray_page_is_skipped_and_the_rest_is_delivered(self):
        self.pulled = {"Eingang/a.md": b"just a note", "Eingang/b.md": ENTRY}
        self.assertEqual(self.run_unchanged(), 0)
        self.assertEqual(self.delivered(), ["Eingang/b.md"])

    def test_a_write_link_holds_delivery_on_an_unchanged_folder(self):
        self.m.open_write_link = lambda: "a public link may change the folder"
        self.assertTrue(str(self.run_unchanged()).startswith("::error::"))
        self.assertEqual((self.pulls, self.folder.puts), ([], []))

    def receive_from(self, build, entries=()):
        """receive() on a copy that `build` fills; the pull itself finds nothing new."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(self.m.subprocess, "run", return_value=Mock(
                returncode=0, stdout='{"forms": 0}', stderr="")):
            out = pathlib.Path(tmp)
            (out / "Eingang").mkdir()
            build(out)
            return self.m.receive(out, ("Eingang",), {k: () for k in entries})

    def test_a_page_the_folder_already_holds_is_not_put_again(self):
        write = lambda out: (out / "Eingang/old.md").write_bytes(b"---\nentry: 3\n---\nEdited by a curator\n")
        self.assertIsNone(self.receive_from(write, ["Eingang/old.md"]))
        self.assertEqual(self.folder.puts, [])

    def test_a_link_stops_delivery(self):
        def link(out):
            (out / "real.md").write_bytes(ENTRY)
            (out / "Eingang/l.md").symlink_to(out / "real.md")
        self.assertIn("is a link", self.receive_from(link))
        self.assertEqual(self.folder.puts, [])

    def test_a_dangling_link_stops_delivery_without_being_read(self):
        link = lambda out: (out / "Eingang/l.md").symlink_to(out / "gone.md")
        self.assertIn("is a link", self.receive_from(link))
        self.assertEqual(self.folder.puts, [])

    def test_an_entry_number_written_with_leading_zeros_shares_its_receipt(self):
        def pages(out):
            (out / ".moss/data/forms/delivered").mkdir(parents=True)
            (out / ".moss/data/forms/delivered/7").touch()
            (out / "Eingang/z.md").write_bytes(b"---\nentry: 007\n---\nBody\n")
        self.assertIsNone(self.receive_from(pages))
        self.assertEqual(self.folder.puts, [])

    def test_an_overlong_entry_number_is_not_a_form_entry(self):
        write = lambda out: (out / "Eingang/n.md").write_bytes(b"---\nentry: " + b"9" * 300 + b"\n---\n")
        self.assertIsNone(self.receive_from(write))
        self.assertEqual(self.folder.puts, [])

    def test_inbox_pages_do_not_change_what_is_published(self):
        files = {"index.md": ("index.md", False, "v1", 0)}
        more = {**files, "Eingang/a.md": ("Eingang/a.md", False, "v2", 0)}
        self.assertEqual(self.m.fingerprint(files, False, ("Eingang",)), self.m.fingerprint(more, False, ("Eingang",)))
        self.assertNotEqual(self.m.fingerprint(files, False), self.m.fingerprint(more, False))


class ProductionRecords(unittest.TestCase):
    def test_a_moved_submission_is_published_as_a_record_on_production_too(self):
        m = load("fokus-lsa")
        entry = b'---\norganisation: "Verein"\nentry: 3\n---\n'
        laid = {}
        m.lay_out = lambda out, contents: laid.update(contents) or (_ for _ in ()).throw(StopIteration)
        folder = Folder({".moss/config.toml": (CONFIG, '"c"'), "index.md": (b"Home", '"i"'),
                         "Kuratiert/Demo/a.md": (entry, '"a"'), "Eingang/b.md": (entry, '"b"')})
        m.dav = folder
        m.listing = lambda: {"": ("", True, "root", 0), **{k: (k, False, e, 0) for k, (_, e) in folder.files.items()}}
        m.load_state = lambda: {}
        m.save_state = lambda *a: None
        m.open_write_link = lambda: None
        m.pay_owed = lambda state: None
        m.fetch = lambda files: {k: folder.files[k][0] for k in files}
        m.receive = lambda *a: None
        m.time.sleep = lambda s: None
        with patch.dict(os.environ, MOSS_PUBLIC_JSON="{}", MOSS_SECRET_KEY="k"), \
                patch.object(m.subprocess, "run", return_value=Mock(returncode=0, stdout="", stderr="")), \
                tempfile.TemporaryDirectory() as tmp, patch.object(m.tempfile, "mkdtemp", return_value=tmp):
            try:
                m.main()
            except (StopIteration, SystemExit):
                pass
        self.assertIn(b"Verein", laid["Kuratiert/Demo/a.md"])
        self.assertNotEqual(laid["Kuratiert/Demo/a.md"], entry)
        self.assertEqual(laid["Eingang/b.md"], entry)


if __name__ == "__main__":
    unittest.main()
