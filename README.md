# Ost, du Fröhliche! publishes itself

The gift guide [Ost, du Fröhliche!](https://ost-du-froehliche.mosspub.page) is a folder on Nextcloud. Anyone can add a tip to its `Geheimtipps` folder in the browser, without an account; the curators copy the tips they like into `Geschenke`. Every few minutes this workflow looks at the folder, and once nobody has changed it for two minutes, publishes it with [moss](https://mosspub.com).

- Nothing runs on the Nextcloud server. GitHub reads the folder over WebDAV, the way any Nextcloud app does.
- A visitor's page is published as its name, its text and its links, wherever it is copied to: no HTML, no scripts, no settings of its own.
- Nothing is published, and the run fails, when the home page or the guest folder is missing, or when more than three of the site's own pages are gone at once. Run the workflow by hand with "gone on purpose" when that was meant.
- After every run the guide's Geheimtipps page is opened; the run fails when it does not answer.
- The publishing key and the Nextcloud login are secrets of this repository. What moss remembers between runs is kept in a Nextcloud folder shared with nobody.

The same workflow publishes [Fokus Sachsen-Anhalt](https://fokus-lsa.mosspub.page) from its own Nextcloud folder. Nobody but its editors can write that folder, so all of it goes out as written; a run publishes nothing while a public link may change the folder. Each site is one row of `SITES` in `publish.py` and has its own GitHub environment holding its publishing key.

Run the workflow by hand from the Actions tab to publish at once, or to publish the test copy.
