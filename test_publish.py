"""publish.py against a Nextcloud kept in memory and a stand-in for moss that records what it was given.

usage: python3 -I test_publish.py
"""
import email.utils, hashlib, http.server, os, pathlib, subprocess, sys, tempfile, threading, unittest
import urllib.parse
from xml.sax.saxutils import escape

HERE = pathlib.Path(__file__).resolve().parent
USER = "ost"
ROOT = f"/remote.php/dav/files/{USER}/"
FOLDER = "Ost, du Fröhliche (Test)/"
OLD = email.utils.formatdate(0, usegmt=True)

# the visitor page the guide must show as text: markup, a script, moss syntax and settings of its own
HOSTILE = (b"---\nlayout: raw\ntitle: Owned\n---\n<script>alert(1)</script>\n<img src=x onerror=alert(1)>\n"
           b"[click](javascript:alert(1))\n\n:::block\n![[x]]\n{{ x }}\n")


class Nextcloud(http.server.BaseHTTPRequestHandler):
    files = {}  # path below ROOT: bytes

    def log_message(self, *args):
        pass

    def path_below(self):
        return urllib.parse.unquote(urllib.parse.urlparse(self.path).path)[len(ROOT):]

    def answer(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PROPFIND(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        top = self.path_below()
        folders = {top.rstrip("/")} | {p.rsplit("/", n)[0] for p in self.files if p.startswith(top)
                                        for n in range(1, p[len(top):].count("/") + 1)}
        rows = [(f + "/", True, "") for f in folders] + [(p, False, hashlib.md5(d).hexdigest())
                                                        for p, d in self.files.items() if p.startswith(top)]
        body = "".join(f"<d:response><d:href>{escape(urllib.parse.quote(ROOT + p))}</d:href><d:propstat><d:prop>"
                       f"<d:getetag>{e}</d:getetag><d:getlastmodified>{OLD}</d:getlastmodified>"
                       f"<d:resourcetype>{'<d:collection/>' if c else ''}</d:resourcetype></d:prop></d:propstat></d:response>"
                       for p, c, e in rows)
        self.answer(207, f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">{body}</d:multistatus>'.encode())

    def do_GET(self):
        data = self.files.get(self.path_below())
        self.answer(200, data) if data is not None else self.answer(404)

    def do_PUT(self):
        self.files[self.path_below()] = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.answer(201)

    def do_MKCOL(self):
        self.answer(405)

    def do_DELETE(self):
        self.answer(204 if self.files.pop(self.path_below(), None) is not None else 404)


# Stands in for `moss deploy <folder>`: keeps a copy of what it was given, and writes a publish record as moss does.
MOSS = r'''
import os, pathlib, shutil, sys
if sys.argv[1] != "deploy":
    sys.exit(0)
folder = pathlib.Path(sys.argv[2])
shutil.copytree(folder, os.environ["GIVEN"], dirs_exist_ok=True)
pathlib.Path(os.environ["GIVEN"] + ".identity").write_text(os.environ.get("MOSS_IDENTITY_DIR", ""))
(folder / ".moss/deploy/records").mkdir(parents=True, exist_ok=True)
(folder / ".moss/deploy/records/r.json").write_text('{"uid": "1a2b3c4d"}')
(folder / ".moss/state.toml").write_text("[deploy]\n")
print("Published 2 pages.")
'''


class InPlace(unittest.TestCase):
    def setUp(self):
        Nextcloud.files = {
            FOLDER + "Ost, du Fröhliche.md": b"# Home",
            FOLDER + ".moss/config.toml": b'[build]\nguest = ["Geheimtipps", "Geheimtipps/Nicht sicher"]\n',
            FOLDER + "Geheimtipps/Nicht sicher/Owned.md": HOSTILE,
        }
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Nextcloud)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        (self.tmp / "moss.py").write_text(MOSS)
        moss = self.tmp / "moss"
        moss.write_text(f"#!/bin/sh\nexec {sys.executable} -I {self.tmp / 'moss.py'} \"$@\"\n")
        moss.chmod(0o755)
        self.env = {"PATH": os.environ["PATH"], "NC_URL": f"http://127.0.0.1:{self.server.server_port}",
                    "NC_USER": USER, "NC_PASSWORD": "pw", "MOSS_PUBLIC_JSON": '{"pubkey": "ab"}',
                    "MOSS_SECRET_KEY": "the-secret", "MOSS_CLI": str(moss), "GIVEN": str(self.tmp / "given")}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def publish(self, *flags):
        return subprocess.run([sys.executable, "-I", str(HERE / "publish.py"), "test", *flags],
                              env=self.env, capture_output=True, text=True, timeout=60)

    def test_the_folder_is_published_as_it_is(self):
        run = self.publish("--now")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        given = self.tmp / "given"
        self.assertEqual((given / "Geheimtipps/Nicht sicher/Owned.md").read_bytes(), HOSTILE)
        self.assertEqual(sorted(p.relative_to(given).as_posix() for p in given.rglob("*") if p.is_file()),
                         [".moss/config.toml", "Geheimtipps/Nicht sicher/Owned.md", "Ost, du Fröhliche.md"])

    def test_the_key_stays_out_of_the_folder(self):
        self.publish("--now")
        identity = pathlib.Path((self.tmp / "given.identity").read_text())
        self.assertEqual((identity / "secret-key").read_text(), "the-secret")
        self.assertFalse(identity.is_relative_to(self.tmp / "given"))
        self.assertFalse(any(b"the-secret" in d for d in Nextcloud.files.values()))

    def test_what_moss_remembers_goes_back_into_the_folder(self):
        self.publish("--now")
        self.assertEqual(Nextcloud.files[FOLDER + ".moss/deploy/records/r.json"], b'{"uid": "1a2b3c4d"}')
        self.assertEqual([p for p in Nextcloud.files if p.endswith("moss.tar.gz")], [])
        again = self.publish()
        self.assertIn("Nothing new", again.stdout, "writing back what moss remembers must not publish again")


if __name__ == "__main__":
    unittest.main()
