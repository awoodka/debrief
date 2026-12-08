"""The jobs state database, <data>/jobs/state/jobs.sqlite: Debrief's Store (runs, fetches,
validators, source state, transactions, migrations) with the jobs tables (migrations/)."""
from pathlib import Path

from ..store.db import Store, dumps, loads
from .night import DAILY

MIGRATIONS = Path(__file__).with_name("migrations")


def state_path(cfg):
    return cfg.data_dir / "state" / "jobs.sqlite"


class JobsStore(Store):
    migrations = MIGRATIONS

    def __init__(self, path):
        super().__init__(path)
        # The site (M4) writes a mark now and then while the nightly run writes too: each waits
        # for the other's transaction instead of failing with "database is locked".
        self.conn.execute("PRAGMA busy_timeout = 30000")

    # ------------------------------------------------------------------ the Tracked mark (M4)
    def tracked(self):
        """{posting_id: when it was marked}."""
        return {r[0]: r[1] for r in self.q("SELECT posting_id, at FROM tracked")}

    def set_tracked(self, posting_id, on, at):
        if on:
            self.run("INSERT OR IGNORE INTO tracked VALUES (?, ?)", (posting_id, at))
        else:
            self.run("DELETE FROM tracked WHERE posting_id=?", (posting_id,))

    # ---------------------------------------------------------------------------- items
    def item(self, source_id, item_key):
        return self.one("SELECT * FROM items WHERE source_id=? AND item_key=?", (source_id, item_key))

    def insert_item(self, source_id, item_key, scope, posting_id, at, content_hash, raw_ref, data, active=True):
        self.run("INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (source_id, item_key, scope, posting_id, at, at, int(active), content_hash, raw_ref, dumps(data)))

    def update_item(self, source_id, item_key, at, active, content_hash, raw_ref, data):
        self.run("""UPDATE items SET last_seen_at=?, active=?, content_hash=?, raw_ref=?, data=?
                    WHERE source_id=? AND item_key=?""",
                 (at, int(active), content_hash, raw_ref, dumps(data), source_id, item_key))

    def active_in_scope(self, source_id, scope):
        return [r["item_key"] for r in self.q(
            "SELECT item_key FROM items WHERE source_id=? AND scope=? AND active=1", (source_id, scope))]

    def newest_published(self, source_id, scope):
        """The latest posted date among a source's listings in one scope, or None."""
        return self.one("SELECT MAX(json_extract(data, '$.published_at')) FROM items WHERE source_id=? AND scope=?",
                        (source_id, scope))[0]

    def top_item_number(self, source_id):
        """The highest number after the colon in a source's item keys ("waas:124344"), or None."""
        return self.one("SELECT MAX(CAST(substr(item_key, instr(item_key, ':') + 1) AS INTEGER)) FROM items WHERE source_id=?",
                        (source_id,))[0]

    def deactivate(self, source_id, item_key):
        self.run("UPDATE items SET active=0 WHERE source_id=? AND item_key=?", (source_id, item_key))

    # ------------------------------------------------------------------------- postings
    def posting(self, posting_id):
        row = self.one("SELECT * FROM postings WHERE posting_id=?", (posting_id,))
        if row is None:
            return None
        d = dict(row)
        d["locations"], d["data"] = loads(d["locations"], []), loads(d["data"], {})
        return d

    def save_posting(self, p):
        cols = ("posting_id", "company", "title", "locations", "url", "board", "published_at", "first_seen_at",
                "last_seen_at", "closed_at", "data")
        row = {**p, "locations": dumps(p["locations"]), "data": dumps(p["data"])}
        self.run(f"INSERT OR REPLACE INTO postings ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                 tuple(row[c] for c in cols))

    def find_key(self, key):
        row = self.one("SELECT posting_id FROM posting_keys WHERE key=?", (key,))
        return row[0] if row else None

    def add_key(self, key, posting_id):
        self.run("INSERT OR IGNORE INTO posting_keys VALUES (?,?)", (key, posting_id))

    def job_keys(self, posting_id):
        return [r[0] for r in self.q("SELECT key FROM posting_keys WHERE posting_id=? AND key LIKE 'job:%'", (posting_id,))]

    def posting_links(self, posting_id):
        """Every listing's link for a posting: source_id, item_key, url, active, published_at, first_seen_at."""
        return self.q("""SELECT source_id, item_key, COALESCE(json_extract(data, '$.url'), '') AS url, active,
                                json_extract(data, '$.published_at') AS published_at, first_seen_at
                         FROM items WHERE posting_id=?""", (posting_id,))

    def open_postings_at(self, company_norm):
        """Open postings whose fuzzy key names this company: posting_id, title, locations (JSON)."""
        return self.q("""SELECT DISTINCT p.posting_id, p.title, p.locations FROM posting_keys k JOIN postings p USING (posting_id)
                         WHERE k.key >= ? AND k.key < ? AND p.closed_at IS NULL ORDER BY p.posting_id""",
                      (f"fz:{company_norm}|", f"fz:{company_norm}}}"))       # "}" sorts right after "|"

    def alias_postings_at(self, company_norm):
        """Open postings whose company/title key was already taken by an earlier posting (a second
        posting of the same title: a repost under a new job id, or the same role in another city).
        They carry an "fa:" alias key, which only the new-grad merge's fallback reads."""
        return self.q("""SELECT DISTINCT p.posting_id, p.title, p.locations FROM posting_keys k JOIN postings p USING (posting_id)
                         WHERE k.key >= ? AND k.key < ? AND p.closed_at IS NULL ORDER BY p.posting_id""",
                      (f"fa:{company_norm}|", f"fa:{company_norm}}}"))

    def open_postings_named(self, prefix):
        """Open postings with an "fz:" or "fa:" key whose company starts with `prefix`, with that
        key's company name: posting_id, title, locations, company."""
        out = {}
        for ns in ("fz:", "fa:"):
            for r in self.q("""SELECT p.posting_id, p.title, p.locations, k.key FROM posting_keys k JOIN postings p USING (posting_id)
                               WHERE k.key >= ? AND k.key < ? AND p.closed_at IS NULL ORDER BY p.posting_id""",
                            (f"{ns}{prefix}", f"{ns}{prefix}~")):
                out.setdefault(r["posting_id"], {"posting_id": r["posting_id"], "title": r["title"],
                                                 "locations": r["locations"], "company": r["key"][3:].split("|", 1)[0]})
        return list(out.values())

    def postings_at(self, company_norm):
        """Every posting, open or closed, whose fuzzy key names this company (the coverage check)."""
        return self.q("""SELECT DISTINCT p.posting_id, p.title, p.locations, p.closed_at FROM posting_keys k
                         JOIN postings p USING (posting_id) WHERE k.key >= ? AND k.key < ? ORDER BY p.posting_id""",
                      (f"fz:{company_norm}|", f"fz:{company_norm}}}"))

    def posting_sources(self, posting_id):
        return {r[0] for r in self.q("SELECT DISTINCT source_id FROM items WHERE posting_id=?", (posting_id,))}

    def any_active(self, posting_id, ignore=()):
        """Whether any listing of the posting is open, not counting the sources in `ignore`."""
        skip = f" AND source_id NOT IN ({','.join('?' * len(ignore))})" if ignore else ""
        return self.one(f"SELECT 1 FROM items WHERE posting_id=? AND active=1{skip} LIMIT 1",
                        (posting_id, *ignore)) is not None

    def save_text(self, posting_id, source_id, text, at):
        self.run("INSERT OR REPLACE INTO posting_text VALUES (?,?,?,?)", (posting_id, source_id, text, at))

    # --------------------------------------------------------------------- scores (M2)
    def score_for(self, posting_id, profile_id):
        row = self.one("SELECT * FROM scores WHERE posting_id=? AND profile_id=?", (posting_id, profile_id))
        if row is None:
            return None
        d = dict(row)
        d["mismatches"], d["keep"] = loads(d["mismatches"], []), bool(d["keep"])
        return d

    def save_score(self, posting_id, profile_id, run_id, at, answer, model, prompt_version):
        self.run("INSERT OR REPLACE INTO scores VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (posting_id, profile_id, run_id, at, answer["score"], int(answer["keep"]), answer["why"],
                  dumps(answer["mismatches"]), model, prompt_version, answer["years_required"]))

    def save_list(self, list_date, run_id, rows, sections=DAILY):
        """rows: [(section, rank, posting_id, score, points)]; replaces that date's rows for these
        sections only, so the catch-up and a morning list on the same date keep each other's."""
        marks = ",".join("?" * len(sections))
        self.run(f"DELETE FROM daily_list WHERE list_date=? AND section IN ({marks})", (list_date, *sections))
        for section, rank, pid, score, pts in rows:
            self.run("INSERT INTO daily_list VALUES (?,?,?,?,?,?,?)", (list_date, run_id, section, rank, pid, score, pts))

    def list_dates(self):
        """Every date with a morning list, newest first: a finished score run, even one that listed nothing."""
        return [r[0] for r in self.q("SELECT DISTINCT run_date FROM runs WHERE kind = 'score' AND finished_at IS NOT NULL "
                                     "ORDER BY run_date DESC")]

    def list_report(self, list_date):
        """The report of list_date's morning list (its last score run), or {}."""
        row = self.one("""SELECT report FROM runs WHERE kind = 'score' AND run_date = ? AND finished_at IS NOT NULL
                          ORDER BY started_at DESC, run_id DESC LIMIT 1""", (list_date,))
        return loads(row[0], {}) if row else {}

    def listed_companies(self, first_date, before_date):
        """The company names on the morning lists dated first_date up to, not including, before_date."""
        return {r[0] for r in self.q("""SELECT DISTINCT p.company FROM daily_list d JOIN postings p USING (posting_id)
                                        WHERE d.section = 'new' AND d.list_date >= ? AND d.list_date < ?""",
                                     (first_date, before_date))}

    # --------------------------------------------------------------- highlighted (revision 5)
    def pool(self, list_date, sections):
        """Open postings never highlighted, except by these sections on this date (a rerun
        replaces them): posting_id, first_seen_at."""
        marks = ",".join("?" * len(sections))
        return self.q(f"""SELECT posting_id, first_seen_at FROM postings WHERE closed_at IS NULL
                          AND posting_id NOT IN (SELECT posting_id FROM highlighted
                                                 WHERE NOT (list_date = ? AND section IN ({marks})))
                          ORDER BY posting_id""", (list_date, *sections))

    def score_since(self, run_date):
        """Where "new tonight" starts for a run dated run_date: the last scoring run's cursor, or
        on a rerun of that date, the cursor before it."""
        rerun = self.get_meta("score_cursor_date") == run_date
        return self.get_meta("score_cursor_prev" if rerun else "score_cursor")

    def save_highlighted(self, list_date, run_id, rows, sections):
        """rows: [(posting_id, section)]; replaces this date's rows for these sections. A posting
        already highlighted elsewhere keeps its first showing."""
        marks = ",".join("?" * len(sections))
        self.run(f"DELETE FROM highlighted WHERE list_date=? AND section IN ({marks})", (list_date, *sections))
        for pid, section in rows:
            self.run("INSERT OR IGNORE INTO highlighted VALUES (?,?,?,?)", (pid, list_date, run_id, section))

    def answered_on(self, run_date, profile_id, kind="score"):
        """How many answers this profile got from `kind` runs dated run_date (the nightly budget)."""
        return self.one("""SELECT COUNT(*) FROM scores s JOIN runs r ON r.run_id = s.run_id
                           WHERE r.run_date=? AND r.kind=? AND s.profile_id=?""", (run_date, kind, profile_id))[0]

    def texts_for(self, posting_id):
        """The longest description any source gave, or None."""
        row = self.one("SELECT text FROM posting_text WHERE posting_id=? ORDER BY length(text) DESC, source_id LIMIT 1",
                       (posting_id,))
        return row[0] if row else None

    def get_meta(self, key):
        row = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return row[0] if row else None

    def set_meta(self, key, value):
        self.run("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))

    # ------------------------------------------------------------------------ directory
    def save_directory(self, board, name, name_norm, source_id, at):
        self.run("INSERT OR REPLACE INTO directory VALUES (?,?,?,?,?)", (board, name, name_norm, source_id, at))

    def directory_by_name(self, name_norm):
        return self.q("SELECT board, name, source_id FROM directory WHERE name_norm=? ORDER BY board, source_id", (name_norm,))

    def directory_like(self, fragment, limit=10):
        return self.q("SELECT DISTINCT board, name FROM directory WHERE name_norm LIKE ? ORDER BY length(name_norm), board LIMIT ?",
                      (f"%{fragment}%", limit))
