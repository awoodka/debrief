"""The jobs site (src/debrief/jobs/web/): the Cloudflare Access gate, the pages, the Tracked mark,
profile and watchlist edits, and the guards (same-site forms only, no writes during a rebuild,
nothing but http(s) links, everything escaped, no scripts)."""
import json
import re
import time
from urllib.parse import urlencode

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from markupsafe import escape
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

from debrief.http import Fetched
from debrief.jobs import collect, config as jconfig, coverage, profile, rank
from debrief.jobs.store import JobsStore, state_path
from debrief.jobs.web import data
from debrief.jobs.web.app import create_app
from debrief.jobs.web.auth import AccessVerifier
from browser_form import browser_submit
from test_jobs_coverage import _sample, job
from test_jobs_score import NOW, ByTitle, Grader, _add, _cfg, _other_us
from test_jobs_collect import it

TEAM, AUD = "testteam", "aud-123"
ISS = f"https://{TEAM}.cloudflareaccess.com"
EMAILS = ["owner@example.com", "owner@example.org"]
ORIGIN = "http://testserver"


def _key(kid):
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(k.public_key()))
    jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return pem, jwk


PEM, JWK = _key("k1")
OTHER_PEM, OTHER_JWK = _key("k2")


def token(email="owner@example.com", aud=AUD, iss=ISS, exp_in=600, pem=PEM, kid="k1", alg="RS256", key=None):
    now = int(time.time())
    claims = {"email": email, "aud": [aud], "iss": iss, "iat": now, "exp": now + exp_in, "type": "app"}
    return jwt.encode(claims, key or pem, algorithm=alg, headers={"kid": kid})


class Certs:
    def __init__(self, keys):
        self.keys, self.calls = keys, 0

    def __call__(self, url):
        self.calls += 1
        assert url == f"{ISS}/cdn-cgi/access/certs"
        return {"keys": self.keys}


@pytest.fixture
def site(tmp_path):
    cfg = _cfg(tmp_path, top_n=2, fresh_bonus={"3": 2, "7": 1})
    _add(cfg, [it("a", title="Software Engineer, New Grad", company="Initech <script>alert(1)</script>",
                  url="https://job-boards.greenhouse.io/initech/jobs/1", published_at="2026-11-03T12:00:00Z"),
               it("b", title="AI Engineer, New Grad", company="Globex", url="javascript:alert(1)"),
               it("c", title="Software Engineer I", company="Hooli"),
               it("w", title="Software Engineer, New Grad", company="Acme")], "2026-11-04T08:00:00Z")
    rank.run(cfg, run_date="2026-11-04", runner=ByTitle({"AI Engineer, New Grad": 8}), now=NOW, log=lambda *a: None)
    _add(cfg, [it("o", title="Software Engineer, New Grad", company="Oldco", published_at="2026-10-02T00:00:00Z")],
         "2026-11-04T09:00:00Z")
    rank.catchup(cfg, run_date="2026-11-04", runner=ByTitle(), now=NOW, log=lambda *a: None, since="2026-10-01", name="older")
    _sample(cfg, "2026-11-04", [job("Software Engineer, New Grad", "Umbrella")])
    coverage.run(cfg, run_date="2026-11-04", now=NOW, log=lambda *a: None)
    certs = Certs([JWK])
    verifier = AccessVerifier(TEAM, AUD, EMAILS, fetch=certs)
    app = create_app(cfg=cfg, verifier=verifier, origin=ORIGIN, env={})
    client = TestClient(app, base_url=ORIGIN)
    client.headers["Cf-Access-Jwt-Assertion"] = token()
    return cfg, client, certs


def ids(cfg):
    s = JobsStore(state_path(cfg))
    out = {s.posting(r[0])["company"]: r[0] for r in s.q("SELECT posting_id FROM postings")}
    s.close()
    return out


# ------------------------------------------------------------------------------------ the gate

@pytest.mark.parametrize("make", [
    lambda: None,
    lambda: "not-a-token",
    lambda: token(exp_in=-60),                                  # expired
    lambda: token(aud="another-app"),
    lambda: token(iss="https://evil.cloudflareaccess.com"),
    lambda: token(email="someone@example.com"),                  # not an allowed email
    lambda: token(pem=OTHER_PEM, kid="k1"),                      # signed by another key
    lambda: token(alg="HS256", key="a-shared-secret-of-forty-bytes-length!!"),   # algorithm confusion
])
def test_the_gate_refuses(site, make):
    _, client, _ = site
    t = make()
    headers = {"Cf-Access-Jwt-Assertion": t} if t else {}
    if not t:
        client.headers.pop("Cf-Access-Jwt-Assertion")
    r = client.get("/", headers=headers)
    assert r.status_code == 403 and "Initech" not in r.text


def test_both_emails_get_in_and_an_unknown_key_is_fetched_once(site):
    _, client, certs = site
    for email in EMAILS:
        assert client.get("/", headers={"Cf-Access-Jwt-Assertion": token(email=email.upper())}).status_code == 200
    before = certs.calls
    assert client.get("/", headers={"Cf-Access-Jwt-Assertion": token(pem=OTHER_PEM, kid="k2")}).status_code == 403
    assert client.get("/", headers={"Cf-Access-Jwt-Assertion": token(pem=OTHER_PEM, kid="k2")}).status_code == 403
    assert certs.calls == before + 1                             # one refetch, then a minute's wait
    certs.keys.append(OTHER_JWK)                                  # Access rotated its keys
    v = AccessVerifier(TEAM, AUD, EMAILS, fetch=certs)
    assert v.email_for(token(pem=OTHER_PEM, kid="k2")) == "owner@example.com"


# ----------------------------------------------------------------------------------- the pages

def test_today_escapes_links_only_http_and_runs_no_script(site):
    cfg, client, _ = site
    r = client.get("/")
    assert r.status_code == 200
    body = r.text
    assert "<script" not in body and "&lt;script&gt;" in body
    assert "javascript:" not in body
    assert 'href="https://job-boards.greenhouse.io/initech/jobs/1"' in body and 'rel="noopener noreferrer"' in body
    assert "AI Engineer, New Grad" in body and rank.BELOW in body
    assert "default-src 'none'" in r.headers["content-security-policy"] and r.headers["x-content-type-options"] == "nosniff"
    assert "owner@example.com" in body                        # who's signed in


def test_a_job_requiring_a_year_shows_its_capped_score_and_why(tmp_path):
    cfg = _cfg(tmp_path)
    _add(cfg, [it("y", title="AI Engineer, New Grad", company="Yearco",
                  text="Requirements: 1+ year of professional software engineering experience.")], "2026-11-04T08:00:00Z")
    rank.run(cfg, run_date="2026-11-04", runner=ByTitle({"AI Engineer, New Grad": 8}), now=NOW, log=lambda *a: None)
    body = _watch_client(cfg, Certs([JWK])).get("/").text
    assert '<span class="score">5</span>' in body and "Requires 1 year of experience: ranked as 5 at most." in body


def test_a_job_outside_the_places_shows_its_lowered_score_and_where(tmp_path):
    cfg = _cfg(tmp_path)
    _other_us(cfg)
    _add(cfg, [it("a", title="AI Engineer, New Grad", company="Atlco", locations=("Atlanta, GA",))], "2026-11-04T08:00:00Z")
    rank.run(cfg, run_date="2026-11-04", runner=ByTitle({"AI Engineer, New Grad": 8}), now=NOW, log=lambda *a: None)
    body = _watch_client(cfg, Certs([JWK])).get("/").text
    assert '<span class="score">6</span>' in body and "Outside your places (Atlanta, GA): ranked 2 lower." in body


def test_the_nearby_section_follows_the_list_with_its_note(tmp_path):
    cfg = _cfg(tmp_path, places={"DC": ["Washington, DC"]}, nearby=["DC"])
    _add(cfg, [it("a", title="AI Engineer, New Grad", company="Listed"),
               it("n", title="Software Engineer, New Grad", company="Near", locations=("Washington, DC",))], "2026-11-04T08:00:00Z")
    rank.run(cfg, run_date="2026-11-04", runner=ByTitle({"AI Engineer, New Grad": 8, "Software Engineer, New Grad": 4}),
             now=NOW, log=lambda *a: None)
    body = _watch_client(cfg, Certs([JWK])).get("/").text
    new, nearby = body.split("<h2>New (1)</h2>")[1].split(f"<h2>{escape(rank.NEARBY)} (1)</h2>")
    assert "Listed" in new and "Near" not in new
    assert str(escape(rank.NOTES["nearby"])) in nearby and "Software Engineer, New Grad" in nearby
    assert "1 new tonight · 1 nearby · 0 below" in body


def test_the_jobs_the_grader_turned_down_follow_the_kept_ones_folded_best_score_first_with_why(tmp_path):
    cfg = _cfg(tmp_path, top_n=1)
    _add(cfg, [it("k", title="AI Engineer, New Grad", company="Keepco"),
               it("b", title="Software Engineer I", company="Belowco"),
               it("t", title="Software Engineer, New Grad", company="Threeco", url="https://jobs.example/threeco"),
               it("c1", title="New Grad: Software Engineer", company="Clearco", url="https://jobs.example/clearco/1"),
               it("c2", title="Software Engineer, New Grad 2027", company="Clearco", locations=("NYC",),
                  url="https://jobs.example/clearco/2")], "2026-11-04T08:00:00Z")
    clearance = {"keep": False, "mismatches": ["requires an active Secret clearance"]}
    rank.run(cfg, run_date="2026-11-04", now=NOW, log=lambda *a: None,
             runner=Grader({"AI Engineer, New Grad": {"score": 8}, "Software Engineer, New Grad": {"years_required": 3, "score": 7},
                            "New Grad: Software Engineer": {**clearance, "score": 4},
                            "Software Engineer, New Grad 2027": {**clearance, "score": 3}}))
    body = _watch_client(cfg, Certs([JWK])).get("/").text
    kept, turned_down = re.split(r"<details>\s*<summary>Turned down by the grader \(2\)</summary>", body)
    assert rank.BELOW in kept and "Belowco" in kept and "Threeco" not in kept and "Clearco" not in kept
    assert (turned_down.index("Threeco") < turned_down.index("requires 3 years, more than 2")
            < turned_down.index("Clearco") < turned_down.index("requires an active Secret clearance"))
    assert '<span class="score">7</span>' in turned_down and '<span class="score">4</span>' in turned_down
    assert 'href="https://jobs.example/threeco"' in turned_down and 'href="https://jobs.example/clearco/1"' in turned_down
    assert 'href="https://jobs.example/clearco/2"' in turned_down and '<span class="score">3</span>' not in turned_down


def test_a_night_the_grader_kept_every_job_has_no_turned_down_section(site):
    _, client, _ = site
    body = client.get("/").text
    assert rank.BELOW in body and "Turned down" not in body


def test_catchup_and_coverage_and_unknown_pages(site):
    _, client, _ = site
    r = client.get("/catchup/older")
    assert r.status_code == 200 and "Older roles" in r.text and "Oldco" in r.text and "posted since Oct 1" in r.text
    assert client.get("/catchup/nope").status_code == 404
    r = client.get("/coverage")
    assert r.status_code == 200 and "Google sample" in r.text and "pending" in r.text


def test_the_coverage_page_names_a_host_that_blocked_a_source(site):
    cfg, client, _ = site
    s = JobsStore(state_path(cfg))
    s.start_run("run-b", "collect", "2026-11-04", "2026-11-04T23:00:00Z")
    collect.finish(cfg, s, {"kind": "collect", "run_id": "run-b", "run_date": "2026-11-04", "started_at": "2026-11-04T23:00:00Z",
                            "profile": {"version": 1, "id": None}, "since": None,
                            "sources": [{"id": "describe", "status": "partial", "requests": 3, "counts": {}, "errors": [],
                                         "warnings": [], "blocked": [{"host": "www.linkedin.com", "why": "HTTP 999",
                                                                      "by": "describe", "skipped": 2}]}]})
    s.close()
    assert "www.linkedin.com blocked us (HTTP 999); 2 requests not made" in client.get("/coverage").text


# ------------------------------------------------------------------------------ the Tracked mark

def test_track_toggles_and_shows_everywhere(site):
    cfg, client, _ = site
    pid = ids(cfg)["Globex"]
    r = client.post("/track", data={"posting_id": pid, "on": "1", "back": "/"}, headers={"Origin": ORIGIN},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/#{data.anchor(pid)}"
    s = JobsStore(state_path(cfg))
    assert pid in s.tracked()
    s.close()
    body = client.get("/").text
    assert f'class="job tracked" id="{data.anchor(pid)}"' in body and "Untrack" in body
    client.post("/track", data={"posting_id": pid, "on": "0", "back": "//evil.example/x"}, headers={"Origin": ORIGIN},
                follow_redirects=False)
    s = JobsStore(state_path(cfg))
    assert pid not in s.tracked()
    s.close()


def test_track_refuses_cross_site_get_and_rebuilds(site):
    cfg, client, _ = site
    pid = ids(cfg)["Globex"]
    r = client.post("/track", data={"posting_id": pid, "on": "1"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/track", data={"posting_id": pid, "on": "1"})                      # no Origin, no Sec-Fetch-Site
    assert r.status_code == 403
    assert client.get("/track").status_code == 405
    collect.rebuilding_marker(cfg).write_text("now")
    r = client.post("/track", data={"posting_id": pid, "on": "1"}, headers={"Origin": ORIGIN})
    assert r.status_code == 503
    collect.rebuilding_marker(cfg).unlink()
    r = client.post("/track", data={"posting_id": pid, "on": "1"}, headers={"Sec-Fetch-Site": "same-origin"},
                    follow_redirects=False)
    assert r.status_code == 303
    s = JobsStore(state_path(cfg))
    assert list(s.tracked()) == [pid]
    s.close()


# --------------------------------------------------------------------------------- the profile

def test_profile_save_and_history(site):
    cfg, client, _ = site
    v0, _ = profile.latest(cfg)
    assert client.post("/profile", data={"action": "save"}, headers={"Origin": ORIGIN}).status_code == 400
    assert profile.latest(cfg)[0] == v0
    form = browser_submit(client.get("/profile").text, "/profile")
    form |= {"filters.max_age_days": "21", "action": "save", "note": "three weeks"}
    r = client.post("/profile", data=form, headers={"Origin": ORIGIN}, follow_redirects=False)
    assert r.status_code == 303 and profile.latest(cfg)[0] == v0 + 1
    assert profile.latest(cfg)[1]["filters"]["max_age_days"] == 21
    assert "three weeks" in client.get("/profile").text
    assert client.get("/profile/v/99").status_code == 404


def pdf(lines):
    ops = ["BT /F1 11 Tf 72 720 Td 14 TL"] + [f"({line}) Tj T*" for line in lines] + ["ET"]
    stream = "\n".join(ops).encode("latin-1")
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % x for x in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


RESUME_LINES = ["Alex Example", "Education: BS Computer Science, Example U, 2027", "Projects: Debrief, a daily briefing"]


def _upload(client, data, name="resume.pdf", kind="application/pdf", **fields):
    form = browser_submit(client.get("/profile").text, "/profile") | fields
    return client.post("/profile", data=form, files={"resume_file": (name, data, kind)}, headers={"Origin": ORIGIN},
                       follow_redirects=False)


def test_uploading_a_pdf_resume_fills_the_box_on_check_and_saves_on_save(site):
    cfg, client, _ = site
    v, before = profile.latest(cfg)
    r = _upload(client, pdf(RESUME_LINES), action="check")
    assert r.status_code == 200 and profile.latest(cfg)[0] == v
    box = r.text.split('name="resume"')[1].split("</textarea>")[0]
    assert all(line in box for line in RESUME_LINES)
    assert "Added, " in r.text.split('<div class="chg">')[1]
    r = _upload(client, pdf(RESUME_LINES), action="save")
    assert r.status_code == 303 and "Saved%20as%20version" in r.headers["location"]
    n, after = profile.latest(cfg)
    assert n == v + 1 and after["resume"].splitlines() == RESUME_LINES and {**after, "resume": None} == {**before, "resume": None}
    assert profile.profile_id(after) != profile.profile_id(before)
    assert "read the resume from resume.pdf" in client.get("/profile").text
    page = client.get("/profile").text
    r = client.post("/profile", data=browser_submit(page, "/profile") | {"action": "save"},
                    files={"resume_file": ("", b"", "application/octet-stream")}, headers={"Origin": ORIGIN}, follow_redirects=False)
    assert r.status_code == 303 and "No%20change" in r.headers["location"] and profile.latest(cfg)[0] == n


def test_a_text_resume_upload_works(site):
    cfg, client, _ = site
    r = _upload(client, "\ufeffAlex Example\r\n\r\n\r\nSkills:\tPython,  Go\u200b\n".encode(), name="resume.md",
                kind="text/markdown", action="save")
    assert r.status_code == 303 and profile.latest(cfg)[1]["resume"] == "Alex Example\n\nSkills: Python, Go"


@pytest.mark.parametrize("data,words", [
    (b"PK\x03\x04\x14\x00\x06\x00\x08\x00\x00\x00!\x00word/document.xml", "isn&#39;t a PDF or plain text"),
    (b"%PDF-1.4 not really a pdf", "couldn&#39;t be read"),
    (pdf([]), "No text found in that file"),
])
def test_an_unreadable_upload_keeps_typing_and_saves_nothing(site, data, words):
    cfg, client, _ = site
    v = profile.latest(cfg)[0]
    r = _upload(client, data, name="resume.docx", kind="application/octet-stream", action="save", skills="Python\r\nRust",
                resume="Typed by hand")
    assert r.status_code == 400 and profile.latest(cfg)[0] == v
    assert words in r.text.split('<label for="i-resume">')[1].split('class="hint"')[0]
    assert "Rust" in r.text.split('name="skills"')[1].split("</textarea>")[0]
    assert "Typed by hand" in r.text.split('name="resume"')[1].split("</textarea>")[0]


def test_a_locked_or_long_pdf_is_explained(site):
    import io
    import pypdf
    cfg, client, _ = site

    def made(pages, password=None):
        w = pypdf.PdfWriter()
        for _ in range(pages):
            w.add_blank_page(612, 792)
        if password:
            w.encrypt(password)
        buf = io.BytesIO()
        w.write(buf)
        return buf.getvalue()
    assert "locked with a password" in _upload(client, made(1, "secret"), action="check").text
    assert "has 11 pages" in _upload(client, made(11), action="check").text


def test_an_oversized_upload_is_refused_before_parsing(site):
    cfg, client, _ = site
    v = profile.latest(cfg)[0]
    r = _upload(client, b"%PDF-" + b"x" * 2_600_000, action="save")
    assert r.status_code == 413 and "too big" in r.text and profile.latest(cfg)[0] == v
    r = client.post("/profile", content=b"--b\r\n" * 600_000, headers={"Origin": ORIGIN, "Content-Type": "multipart/form-data; boundary=b"})
    assert r.status_code == 413 and profile.latest(cfg)[0] == v


def test_a_save_sent_in_chunks_still_saves(site):
    cfg, client, _ = site
    v = profile.latest(cfg)[0]
    form = browser_submit(client.get("/profile").text, "/profile") | {"action": "save", "wants": "Only AI roles."}
    body = urlencode(form).encode()
    r = client.post("/profile", content=iter([body[:100], body[100:]]), follow_redirects=False,
                    headers={"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 303 and profile.latest(cfg)[0] == v + 1
    assert profile.latest(cfg)[1]["wants"] == "Only AI roles."


def test_an_upload_keeps_the_guards(site):
    cfg, client, _ = site
    v = profile.latest(cfg)[0]
    form = browser_submit(client.get("/profile").text, "/profile") | {"action": "save"}
    files = {"resume_file": ("resume.pdf", pdf(RESUME_LINES), "application/pdf")}
    assert client.post("/profile", data=form, files=files).status_code == 403
    assert client.post("/profile", data=form, files=files, headers={"Origin": "https://evil.example"}).status_code == 403
    assert profile.latest(cfg)[0] == v


# ------------------------------------------------------------------------------- the watchlist

class Boards:
    user_agent = "t"

    def request(self, method, url, params=None, json_body=None, headers=None):
        body = {"jobs": [{"id": 1, "title": "SWE"}, {"id": 2, "title": "MLE"}]} if "globex" in url else None
        if body is None:
            return Fetched(url=url, final_url=url, status=404, error="HTTP 404")
        return Fetched(url=url, final_url=url, status=200, headers={"content-type": "application/json"},
                       content=json.dumps(body).encode())

    def get(self, url, **kw):
        return self.request("GET", url)


def test_watchlist_add_and_remove(site):
    cfg, _, certs = site
    app = create_app(cfg=cfg, verifier=AccessVerifier(TEAM, AUD, EMAILS, fetch=certs), origin=ORIGIN, env={}, client=Boards())
    client = TestClient(app, base_url=ORIGIN)
    client.headers["Cf-Access-Jwt-Assertion"] = token()
    v0 = profile.latest(cfg)[0]
    r = client.post("/watchlist/add", data={"name": "Globex", "url": "https://job-boards.greenhouse.io/globex", "kind": "startup"},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200 and "Added Globex to Startups (board greenhouse:globex" in r.text
    assert profile.latest(cfg)[0] == v0 + 1 and "greenhouse:globex" in r.text
    r = client.post("/watchlist/add", data={"name": "globex", "kind": "large"}, headers={"Origin": ORIGIN})
    assert "already on the watchlist" in r.text
    r = client.get("/watchlist/remove?name=Globex")
    assert r.status_code == 200 and "Remove Globex?" in r.text and profile.latest(cfg)[0] == v0 + 1   # asking changes nothing
    r = client.post("/watchlist/remove", data={"name": "Globex"}, headers={"Origin": ORIGIN})
    assert "Removed Globex" in r.text and "greenhouse:globex" not in r.text.split("</nav>")[1].split("Removed")[0]


def test_add_puts_a_company_on_the_chosen_list(site):
    cfg, _, certs = site
    client = _watch_client(cfg, certs)
    v = profile.latest(cfg)[0]
    r = client.post("/watchlist/add", data={"name": "Globex", "url": "https://job-boards.greenhouse.io/globex", "kind": "large"},
                    headers={"Origin": ORIGIN}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("#large")
    assert _company(cfg, 1) | {"note": ""} == {"name": "Globex", "board": "greenhouse:globex", "kind": "large", "note": ""}
    page = client.get("/watchlist").text
    large, startups = page.split('id="large"')[1].split("</section>")[0], page.split('id="startups"')[1].split("</section>")[0]
    assert "Globex" in large and "Acme" not in large and "Acme" in startups and "Globex" not in startups
    r = client.post("/watchlist/add", data={"name": "Initech", "kind": "medium"}, headers={"Origin": ORIGIN})
    assert "Add it from one of the two lists." in r.text and profile.latest(cfg)[0] == v + 1


def _edit(client, *form, **changes):
    fields = browser_submit(client.get("/watchlist").text, "/watchlist/edit") if not form else form[0]
    return client.post("/watchlist/edit", data={"action": "save", **fields, **changes}, headers={"Origin": ORIGIN}, follow_redirects=False)


def _company(cfg, i=0):
    return profile.latest(cfg)[1]["companies"][i]


def _with_companies(cfg, companies):
    _, d = profile.latest(cfg)
    return profile.save(cfg, {**d, "companies": companies})[0]


def test_watchlist_board_and_note_can_be_set_and_cleared(site):
    cfg, client, _ = site
    _with_companies(cfg, [{"name": "Acme"}, {"name": "Globex", "board": None}])
    v = profile.latest(cfg)[0]
    r = _edit(client, **{"companies.0.board": "https://jobs.lever.co/acme/123"})
    assert r.status_code == 303 and "/watchlist?msg=Saved" in r.headers["location"]
    assert _company(cfg) == {"name": "Acme", "board": "lever:acme"} and _company(cfg, 1) == {"name": "Globex", "board": None}
    assert profile.latest(cfg)[0] == v + 1
    _edit(client, **{"companies.0.board": "ashby:acme", "companies.0.note": "dream job"})
    assert _company(cfg) == {"name": "Acme", "board": "ashby:acme", "note": "dream job"}
    assert "dream job" in client.get("/watchlist").text
    _edit(client, **{"companies.0.note": "", "companies.0.board": ""})
    assert _company(cfg) == {"name": "Acme", "board": None}


def test_a_company_moves_between_lists_in_boards_and_notes(site):
    cfg, client, _ = site
    _with_companies(cfg, [{"name": "Acme"}, {"name": "Globex", "board": None, "kind": "startup"}])
    page = client.get("/watchlist").text
    assert '<option value="" selected>Choose</option>' in page.split('name="companies.0.kind"')[1].split("</select>")[0]
    r = _edit(client, **{"companies.1.kind": "large"})
    assert r.status_code == 303 and _company(cfg, 1) == {"name": "Globex", "board": None, "kind": "large"}
    assert _company(cfg) == {"name": "Acme"}
    r = _edit(client, **{"companies.1.kind": "medium"})
    assert r.status_code == 400 and "Pick one of the options." in r.text and _company(cfg, 1)["kind"] == "large"


def test_an_untouched_watchlist_form_is_a_no_change_with_every_shape_of_company(site):
    cfg, client, _ = site
    v = _with_companies(cfg, [{"name": "Acme"}, {"name": "B & <C>", "board": None, "kind": "large"}, {"name": "D", "board": "lever:d", "note": ""},
                              {"name": " Padded ", "note": "two\nlines", "kind": "startup"}])
    before = profile.profile_id(profile.latest(cfg)[1])
    r = _edit(client)
    assert r.status_code == 303 and "No%20change" in r.headers["location"]
    assert profile.latest(cfg)[0] == v and profile.profile_id(profile.latest(cfg)[1]) == before


def test_the_watchlist_form_has_one_way_to_add_and_one_way_to_remove(site):
    cfg, client, _ = site
    page = client.get("/watchlist").text
    fields = browser_submit(page, "/watchlist/edit")
    assert sorted(k for k in fields if k.startswith("companies")) == ["companies.0.board", "companies.0.kind", "companies.0.name",
                                                                       "companies.0.note"]
    assert "companies.0.remove" not in page and "companies.1" not in page
    assert page.count('action="/watchlist/add"') == 2 and page.count("/watchlist/remove?name=Acme") == 1
    assert browser_submit(page.split('id="large"')[1].split("</section>")[0], "/watchlist/add") == {"kind": "large", "name": "", "url": ""}
    assert browser_submit(page.split('id="startups"')[1].split("</section>")[0], "/watchlist/add")["kind"] == "startup"


def test_a_bad_board_or_name_is_refused_on_its_field_in_plain_words(site):
    cfg, client, _ = site
    v = profile.latest(cfg)[0]
    r = _edit(client, **{"companies.0.board": "monster:acme", "companies.0.note": "kept"})
    assert r.status_code == 400 and "Systems: greenhouse" in r.text.split('name="companies.0.board"')[1].split('class="hint"')[0]
    assert 'value="monster:acme"' in r.text and 'value="kept"' in r.text and "does not match" not in r.text
    r = _edit(client, **{"companies.0.board": "https://example.com/careers"})
    assert r.status_code == 400 and "isn&#39;t a job board we can read" in r.text
    r = _edit(client, **{"companies.0.name": ""})
    assert r.status_code == 400 and "To take it off, use Remove." in r.text
    assert profile.latest(cfg)[0] == v


def test_renaming_onto_a_hidden_company_lands_on_the_name(site):
    cfg, client, _ = site
    _, d = profile.latest(cfg)
    profile.save(cfg, {**d, "filters": {**d["filters"], "blocklist": ["Hidden"]}})
    r = _edit(client, **{"companies.0.name": "Hidden"})
    assert r.status_code == 400 and "Hidden is on both" in r.text.split('name="companies.0.name"')[1].split('class="hint"')[0]


def test_watchlist_edit_keeps_the_guards(site):
    cfg, client, _ = site
    fields = browser_submit(client.get("/watchlist").text, "/watchlist/edit") | {"companies.0.note": "n", "action": "save", "note": "mine"}
    v = profile.latest(cfg)[0]
    assert client.post("/watchlist/edit", data=fields, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/watchlist/edit", data=fields).status_code == 403
    collect.rebuilding_marker(cfg).write_text("now")
    r = client.post("/watchlist/edit", data=fields, headers={"Origin": ORIGIN})
    assert r.status_code == 503 and 'name="companies.0.note" value="n"' in r.text and 'value="mine"' in r.text
    assert client.post("/watchlist/edit", data={**fields, "action": "check"}, headers={"Origin": ORIGIN}).status_code == 200
    collect.rebuilding_marker(cfg).unlink()
    assert profile.latest(cfg)[0] == v


def test_a_stale_watchlist_form_keeps_an_add_when_untouched_and_explains_when_not(site):
    cfg, client, _ = site
    page = client.get("/watchlist").text
    _, d = profile.latest(cfg)
    v, _ = profile.save(cfg, {**d, "companies": d["companies"] + [{"name": "Globex", "board": None}]})
    r = _edit(client, browser_submit(page, "/watchlist/edit"))
    assert r.status_code == 303 and "No%20change" in r.headers["location"] and profile.latest(cfg)[0] == v
    r = _edit(client, browser_submit(page, "/watchlist/edit"), **{"companies.0.note": "mine"})
    assert r.status_code == 409 and "added Globex" in r.text and 'value="mine"' in r.text and profile.latest(cfg)[0] == v


def test_a_stale_settings_page_and_the_watchlist_form_change_only_their_own_settings(site):
    cfg, client, _ = site
    page = client.get("/watchlist").text
    _, d = profile.latest(cfg)
    profile.save(cfg, {**d, "wants": "Newer."})
    r = _edit(client, browser_submit(page, "/watchlist/edit"), **{"companies.0.note": "mine"})
    assert r.status_code == 303 and "elsewhere%20to%20In%20your%20own%20words" in r.headers["location"]
    _, now = profile.latest(cfg)
    assert now["wants"] == "Newer." and now["companies"][0]["note"] == "mine"


def test_the_watchlist_has_no_edit_form_before_a_profile_exists(tmp_path):
    cfg = jconfig.load(env={"DEBRIEF_DATA_DIR": str(tmp_path)})
    app = create_app(cfg=cfg, verifier=AccessVerifier(TEAM, AUD, EMAILS, fetch=Certs([JWK])), origin=ORIGIN, env={})
    client = TestClient(app, base_url=ORIGIN)
    client.headers["Cf-Access-Jwt-Assertion"] = token()
    page = client.get("/watchlist")
    assert page.status_code == 200 and "/watchlist/edit" not in page.text and "No companies yet" in page.text
    assert client.post("/watchlist/edit", data={"action": "save"}, headers={"Origin": ORIGIN}, follow_redirects=False).status_code == 303


def _watch_client(cfg, certs, boards=None, **kw):
    app = create_app(cfg=cfg, verifier=AccessVerifier(TEAM, AUD, EMAILS, fetch=certs), origin=ORIGIN, env={}, client=boards or Boards())
    client = TestClient(app, base_url=ORIGIN, **kw)
    client.headers["Cf-Access-Jwt-Assertion"] = token()
    return client


def test_adding_a_hidden_company_is_explained_not_a_500(site):
    cfg, _, certs = site
    _, d = profile.latest(cfg)
    v, _ = profile.save(cfg, {**d, "filters": {**d["filters"], "blocklist": ["Globex"]}})
    client = _watch_client(cfg, certs, raise_server_exceptions=False)
    r = client.post("/watchlist/add", data={"name": "Globex", "url": "https://job-boards.greenhouse.io/globex", "kind": "large"},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200 and "Companies to hide" in r.text and profile.latest(cfg)[0] == v


def test_a_save_during_the_board_lookup_is_not_reverted(site):
    cfg, _, certs = site

    class SavesDuringLookup(Boards):
        def request(self, method, url, params=None, json_body=None, headers=None):
            _, d = profile.latest(cfg)
            profile.save(cfg, {**d, "wants": "Changed during the lookup."})
            return super().request(method, url, params, json_body, headers)

    client = _watch_client(cfg, certs, boards=SavesDuringLookup())
    r = client.post("/watchlist/add", data={"name": "Globex", "url": "https://job-boards.greenhouse.io/globex", "kind": "startup"},
                    headers={"Origin": ORIGIN})
    assert "Added Globex" in r.text
    _, now = profile.latest(cfg)
    assert now["wants"] == "Changed during the lookup." and "Globex" in [c["name"] for c in now["companies"]]


def test_safe_url():
    assert data.safe_url("https://a.test/x") == "https://a.test/x"
    assert data.safe_url("javascript:alert(1)") is None and data.safe_url("//a.test") is None and data.safe_url(None) is None
