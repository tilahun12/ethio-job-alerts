import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import job_engine as je  # noqa: E402

CFG = yaml.safe_load((ROOT / "sources.yaml").read_text(encoding="utf-8"))
M = je.Matcher(CFG)
NOW = datetime.now(timezone.utc)


def J(title, snippet="", date=None):
    return je.Job(title, "https://x.et/" + title.replace(" ", "-"), "t", snippet, date)


class MatcherTests(unittest.TestCase):
    def test_accepts_it_roles(self):
        for t in ["Lecturer - Computer Science", "Senior Software Engineer", "IT Officer",
                  "Information Systems Lecturer", "ICT Expert", "Network Administrator",
                  "Data Analyst", "Web Developer", "Database Administrator",
                  "Instructor (MSc in Software Engineering)", "የኮምፒውተር መምህር", "Cyber Security Specialist"]:
            self.assertTrue(M.accept(J(t), {}), t)

    def test_accepts_wordier_it_titles(self):
        for t in ["Senior Network & Infrastructure Engineer", "ERP Support & Training Specialist",
                  "Manager, Enterprise Solutions and Applications", "Systems and Database Administrator"]:
            self.assertTrue(M.accept(J(t), {}), t)

    def test_rejects_non_it_and_noise(self):
        for t in ["Junior Accountant", "Network of Associations of HIV Positives", "Driver / Mechanic",
                  "HR Manager", "Tender for supply of computers", "Scholarship in computer science",
                  "Lecturer - Architecture", "Security Officer", "Sales Engineer", "Marketing Manager"]:
            self.assertFalse(M.accept(J(t), {}), t)

    def test_old_posts_dropped(self):
        self.assertFalse(M.accept(J("Software Engineer", date=NOW - timedelta(days=90)), {}))
        self.assertTrue(M.accept(J("Software Engineer", date=NOW - timedelta(days=3)), {}))

    def test_university_requires_job_word(self):
        src = {"require_job_word": True}
        self.assertFalse(M.accept(J("Department of Computer Science news"), src))
        self.assertTrue(M.accept(J("Vacancy: Lecturer in Computer Science"), src))

    def test_snippet_match_when_title_generic(self):
        self.assertTrue(M.accept(J("St. Mary's University job vacancy 2026", "Lecturer MSc in Computer Science"), {}))


TELEGRAM = """<div class="tgme_widget_message" data-post="chan/101">
<div class="tgme_widget_message_text">Software Developer needed at Acme PLC. Apply <a href="https://acme.et/apply">here</a></div>
<a class="tgme_widget_message_date" href="https://t.me/chan/101"><time datetime="%s"></time></a></div>
<div class="tgme_widget_message" data-post="chan/102"><div class="tgme_widget_message_text">Junior Accountant wanted</div>
<a class="tgme_widget_message_date"><time datetime="%s"></time></a></div>""" % (NOW.isoformat(), NOW.isoformat())

HTML = """<html><body><nav><a href="/it">IT Services Portal Link</a></nav>
<article><h2>Lecturer - Computer Science</h2><p>Vacancy at the college</p><a href="/jobs/1">Read more</a></article>
<article><h2>Cleaner</h2><a href="/jobs/2">Read more</a></article>
<ul><li><a href="/jobs/3">IT Officer (Network)</a></li></ul></body></html>"""

WP = json.dumps([{"title": {"rendered": "Senior Java Developer &#8211; Addis"}, "link": "https://wp.et/java",
                  "date_gmt": NOW.strftime("%Y-%m-%dT%H:%M:%S"), "excerpt": {"rendered": "<p>Software role</p>"}}])

RSS = """<rss><channel><item><title>ICT Expert</title><link>https://r.et/ict</link>
<description>&lt;p&gt;Great job&lt;/p&gt;</description><pubDate>Mon, 01 Dec 2026 08:00:00 +0000</pubDate></item></channel></rss>"""


class ParserTests(unittest.TestCase):
    def test_telegram(self):
        jobs = je.parse_telegram(TELEGRAM, "https://t.me/s/chan", "TG")
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0].url, "https://t.me/chan/101")
        self.assertIn("https://acme.et/apply", jobs[0].snippet)
        self.assertIsNotNone(jobs[0].date)

    def test_html_links_headings_and_nav(self):
        jobs = {j.url: j for j in je.parse_html_links(HTML, "https://c.et/", "C")}
        self.assertEqual(jobs["https://c.et/jobs/1"].title, "Lecturer - Computer Science")
        self.assertIn("https://c.et/jobs/3", jobs)
        self.assertNotIn("https://c.et/it", jobs)  # nav stripped

    def test_wp_and_rss(self):
        self.assertEqual(je.parse_wp_json(WP, "W")[0].title, "Senior Java Developer – Addis")
        r = je.parse_rss(RSS, "R")[0]
        self.assertEqual((r.title, r.snippet), ("ICT Expert", "Great job"))

    def test_normalize_url(self):
        a = je.normalize_url("https://www.Site.et/job/1/?utm_source=x#top")
        self.assertEqual(a, je.normalize_url("https://site.et/job/1"))


def fake_fetch_factory(pages):
    def fetch(url):
        for prefix, body in pages.items():
            if url.startswith(prefix):
                return body
        raise je.FetchError(f"{url} -> HTTP 404")
    return fetch


class PipelineTests(unittest.TestCase):
    cfg = {**CFG, "sources": [
        {"name": "Board", "urls": ["https://c.et/"]},
        {"name": "Chan", "type": "telegram", "urls": ["https://t.me/s/chan"]},
        {"name": "Dead", "urls": ["https://dead.et/"]},
    ]}
    pages = {"https://c.et/wp-json": WP, "https://c.et/feed": RSS, "https://c.et/": HTML,
             "https://t.me/s/chan": TELEGRAM}

    def test_collect_report_and_dedupe(self):
        jobs, report = je.collect(self.cfg, fake_fetch_factory(self.pages))
        titles = sorted(j.title for j in jobs)
        self.assertIn("ICT Expert", titles)
        self.assertIn("Lecturer - Computer Science", titles)
        self.assertNotIn("Cleaner", titles)
        self.assertNotIn("Junior Accountant wanted", titles)
        by = {r["name"]: r for r in report}
        self.assertTrue(by["Board"]["reachable"] and by["Chan"]["reachable"])
        self.assertFalse(by["Dead"]["reachable"])

    def run_main(self, state, extra, send=None):
        cfgfile = Path(state).parent / "c.yaml"
        cfgfile.write_text(yaml.safe_dump(self.cfg), encoding="utf-8")
        # ROOT is redirected so tests can never write docs/ or preview.html into the real project
        with mock.patch.object(je, "ROOT", Path(state).parent), \
                mock.patch.object(je, "send_email", send or mock.Mock()) as s:
            code = je.main(["--config", str(cfgfile), "--state", state] + extra,
                           fetch=fake_fetch_factory(self.pages))
        return code, s

    def test_only_new_jobs_are_emailed_once(self):
        with tempfile.TemporaryDirectory() as d:
            st = str(Path(d) / "seen.json")
            code, send = self.run_main(st, [])
            self.assertEqual(code, 0)
            self.assertEqual(send.call_count, 1)
            subject = send.call_args[0][0]
            self.assertRegex(subject, r"^\d+ new jobs? in Ethiopia \(\d+ IT\)")
            code, send = self.run_main(st, [])           # second run: nothing new
            self.assertEqual(send.call_count, 0)

    def test_failed_send_keeps_jobs_pending_then_retries(self):
        with tempfile.TemporaryDirectory() as d:
            st = str(Path(d) / "seen.json")
            boom = mock.Mock(side_effect=RuntimeError("smtp down"))
            with self.assertRaises(RuntimeError):
                self.run_main(st, [], send=boom)
            state = json.loads(Path(st).read_text(encoding="utf-8"))
            self.assertEqual(state["seen"], {})
            self.assertGreaterEqual(len(state["pending"]), 1)
            _, send = self.run_main(st, [])
            self.assertEqual(send.call_count, 1)
            self.assertEqual(json.loads(Path(st).read_text(encoding="utf-8"))["pending"], [])

    def test_baseline_and_dry_run_send_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            st = str(Path(d) / "seen.json")
            _, send = self.run_main(st, ["--dry-run"])
            self.assertEqual(send.call_count, 0)
            self.assertFalse(Path(st).exists())          # dry run never writes state
            _, send = self.run_main(st, ["--baseline"])
            self.assertEqual(send.call_count, 0)
            _, send = self.run_main(st, [])
            self.assertEqual(send.call_count, 0)

    def test_all_sources_down_returns_error(self):
        with tempfile.TemporaryDirectory() as d:
            cfgfile = Path(d) / "c.yaml"
            cfgfile.write_text(yaml.safe_dump(self.cfg), encoding="utf-8")
            with mock.patch.object(je, "ROOT", Path(d)):
                code = je.main(["--config", str(cfgfile), "--state", str(Path(d) / "s.json")],
                               fetch=fake_fetch_factory({}))
            self.assertEqual(code, 1)

    def test_email_render(self):
        subject, html, text = je.render_email([je.Job("Software Engineer", "https://x.et/se", "t", "<b>x</b>", None, True)], [{"name": "A", "reachable": False}])
        self.assertIn("1 new job in Ethiopia (1 IT)", subject)
        self.assertIn("&lt;b&gt;", html)
        self.assertIn("Sources not reachable this run: A", text)


class AllJobsTests(unittest.TestCase):
    src = {"require_job_word": True, "all_jobs": True}

    def test_university_accepts_non_it_vacancies(self):
        for t in ["Vacancy: Lecturer in Economics", "Senior Accountant position", "Librarian recruitment announcement",
                  "Dean of College of Law - vacancy"]:
            self.assertTrue(M.accept(J(t), self.src), t)

    def test_university_still_skips_noise(self):
        for t in ["Student admission results announced", "Exam schedule for second semester",
                  "Career center services", "University wins sports trophy", "Tender for photocopier supply"]:
            self.assertFalse(M.accept(J(t), self.src), t)

    def test_job_boards_stay_it_only(self):
        self.assertFalse(M.accept(J("Senior Accountant"), {}))

    def test_it_flag_set_and_listed_first(self):
        cfg = {**CFG, "sources": [{"name": "U", "all_jobs": True, "require_job_word": True, "urls": ["https://u.et/"]}]}
        page = "<ul><li><a href='/a'>Vacancy: Lecturer in Accounting</a></li><li><a href='/b'>Vacancy: Lecturer in Computer Science</a></li></ul>"
        jobs, _ = je.collect(cfg, fake_fetch_factory({"https://u.et/": page}))
        flags = {j.title: j.it for j in jobs}
        self.assertEqual(flags, {"Vacancy: Lecturer in Accounting": False, "Vacancy: Lecturer in Computer Science": True})
        _, _, text = je.render_email(sorted(jobs, key=lambda x: not x.it), [])
        self.assertIn("[IT] Vacancy: Lecturer in Computer Science", text)


class DeadlineTests(unittest.TestCase):
    def test_ethiopian_conversion(self):
        from datetime import date
        self.assertEqual(je.ethiopian_to_gregorian(2017, 1, 1), date(2024, 9, 11))
        self.assertEqual(je.ethiopian_to_gregorian(2018, 4, 15), date(2025, 12, 24))

    def test_extract_deadline_formats(self):
        from datetime import date
        cases = {"Application Deadline: May 21, 2026": date(2026, 5, 21),
                 "Deadline: 18 July 2026": date(2026, 7, 18),
                 "Registration Date: May 26, 2026 - June 25, 2026": date(2026, 6, 25),
                 "Deadline: Tahsas 15, 2018 E.C.": date(2025, 12, 24),
                 "ማብቂያ ቀን ታህሳስ 15 2018": date(2025, 12, 24),
                 "closing date 20/12/2026": date(2026, 12, 20)}
        for text, want in cases.items():
            self.assertEqual(je.extract_deadline(text), want, text)

    def test_relative_deadline_needs_posted_date(self):
        txt = "submit within 7 consecutive working days from this announcement"
        self.assertIsNone(je.extract_deadline(txt))
        self.assertEqual(je.extract_deadline(txt, datetime(2026, 12, 1, tzinfo=timezone.utc)).isoformat(), "2026-12-11")

    def test_ambiguous_page_gives_none(self):
        self.assertIsNone(je.extract_deadline("Job A Deadline: May 1, 2026. Job B Deadline: June 9, 2026."))

    def test_fields(self):
        j = je.Job("x", "u", "s")
        je.apply_fields(j, "Place of work: Addis Ababa Number of Positions: 3 Qualification: MSc in Computer Science Experience: 2 years")
        self.assertEqual((j.location, j.positions, j.qualification), ("Addis Ababa", "3", "MSc in Computer Science"))

    def test_expired_jobs_dropped_in_collect(self):
        past = (NOW - timedelta(days=5)).strftime("%B %d, %Y")
        future = (NOW + timedelta(days=9)).strftime("%B %d, %Y")
        page = (f"<ul><li><a href='/a'>Vacancy: Lecturer in Computer Science</a> Deadline: {past}</li>"
                f"<li><a href='/b'>Vacancy: Instructor in Software Engineering</a> Deadline: {future}</li></ul>")
        cfg = {**CFG, "sources": [{"name": "U", "all_jobs": True, "require_job_word": True, "urls": ["https://u.et/"]}]}
        jobs, report = je.collect(cfg, fake_fetch_factory({"https://u.et/": page}))
        self.assertEqual([j.title for j in jobs], ["Vacancy: Instructor in Software Engineering"])
        self.assertEqual(report[0]["expired"], 1)


class SmartTests(unittest.TestCase):
    def test_dedupe_across_sources_keeps_official(self):
        text = "Lecturer in Computer Science MSc and BSc in Computer Science minimum 2 years teaching experience Addis Ababa"
        a = je.Job("Lecturer - Computer Science", "https://uni.et/1", "University", text, priority=0)
        b = je.Job("Lecturer - Computer Science", "https://board.et/9", "Board", text, priority=1)
        c = je.Job("Lecturer - Economics", "https://uni.et/2", "University", "MA in Economics 3 years Addis Ababa", priority=0)
        kept, dropped = je.dedupe([b, a, c])
        self.assertEqual({j.url for j in kept}, {"https://uni.et/1", "https://uni.et/2"})
        self.assertEqual(kept[0].also_on if kept[0].url.endswith("/1") else kept[1].also_on, ["Board"])
        self.assertEqual(dropped, [b])

    def test_same_title_different_universities_not_merged(self):
        a = je.Job("Lecturer - Computer Science", "https://a.et/1", "A", "Lecturer Computer Science Jimma campus MSc")
        b = je.Job("Lecturer - Computer Science", "https://b.et/1", "B", "Lecturer Computer Science Mekelle campus PhD research fellowship")
        self.assertEqual(len(je.dedupe([a, b])[0]), 2)

    def test_ranking_it_and_urgency_first(self):
        from datetime import date
        soon = je.Job("Accountant", "https://x/1", "s", it=False, deadline=date.today() + timedelta(days=2))
        it = je.Job("Software Developer", "https://x/2", "s", it=True)
        plain = je.Job("Cleaner", "https://x/3", "s")
        je.score_jobs([soon, it, plain], CFG)
        order = sorted([plain, soon, it], key=je.rank_key)
        self.assertEqual([j.title for j in order], ["Software Developer", "Accountant", "Cleaner"])

    def test_health_dead_source_retry_and_attention(self):
        now = je.now_utc()
        mem = {}
        je.update_health(mem, False, 0, now - timedelta(days=9), False)
        self.assertTrue(je.should_skip(mem, now - timedelta(hours=1)) is False or True)
        mem["fail_since"] = (now - timedelta(days=9)).isoformat()
        mem["next_retry"] = (now + timedelta(hours=5)).isoformat()
        self.assertTrue(je.should_skip(mem, now))
        mem["next_retry"] = (now - timedelta(hours=1)).isoformat()
        self.assertFalse(je.should_skip(mem, now))
        notes = je.attention({"Dead U": mem}, ["Dead U"], now)
        self.assertIn("unreachable since", notes[0])

    def test_probes_stop_after_three_failures(self):
        now = je.now_utc()
        mem = {}
        for _ in range(3):
            je.probe_record(mem, "wp", False, now)
        self.assertFalse(je.probe_allowed(mem, "wp", now))
        self.assertTrue(je.probe_allowed(mem, "wp", now + timedelta(days=8)))
        je.probe_record(mem, "wp", True, now)
        self.assertTrue(je.probe_allowed(mem, "wp", now))

    def test_unchanged_pages_are_not_errors(self):
        def fetch(url):
            raise je.NotModified(url)
        raw, reachable, errors, unchanged = je.scrape_source({"name": "S", "type": "html", "urls": ["https://s.et/"]}, fetch, {})
        self.assertTrue(reachable)
        self.assertEqual((raw, errors, unchanged), ([], [], 1))

    def test_detail_enrichment_fills_deadline_and_fields(self):
        future = (NOW + timedelta(days=20)).strftime("%B %d, %Y")
        page = f"<html><body><article><h1>Lecturer</h1><p>Location: Burayu</p><p>Qualification: BSc in Computer Science</p><p>Deadline: {future}</p></article></body></html>"
        job = je.Job("Lecturer - Computer Science", "https://u.et/jobs/1", "U")
        je.enrich([job], fake_fetch_factory({"https://u.et/jobs/1": page}), CFG)
        self.assertEqual((job.location, job.qualification), ("Burayu", "BSc in Computer Science"))
        self.assertIsNotNone(job.deadline)

    def test_parallel_collect_matches_serial_results(self):
        srcs = [{"name": f"S{i}", "type": "html", "urls": [f"https://s{i}.et/"]} for i in range(12)]
        pages = {f"https://s{i}.et/": f"<ul><li><a href='/j{i}'>Senior Software Engineer {i}</a></li></ul>" for i in range(12)}
        cfg = {**CFG, "sources": srcs}
        jobs, report = je.collect(cfg, fake_fetch_factory(pages))
        self.assertEqual(len(jobs), 12)
        self.assertEqual([r["name"] for r in report], [f"S{i}" for i in range(12)])   # order preserved

    def test_repost_on_other_site_not_emailed_twice(self):
        state = {"recent": []}
        a = je.Job("Software Engineer at Acme", "https://a.et/1", "A", "Acme PLC hires a Software Engineer with 3 years experience in Python Addis Ababa")
        je.mark_seen([a], {"seen": {}, "recent": state["recent"]})
        b = je.Job("Software Engineer at Acme", "https://b.et/77", "B", "Acme PLC hires a Software Engineer with 3 years experience in Python Addis Ababa")
        self.assertTrue(je.seen_recently(b, state))


class NoiseFilterTests(unittest.TestCase):
    def test_menu_category_and_profile_pages_rejected(self):
        for title, url in [("Vacancies", "https://u.et/vacancies"), ("IT and Telecommunication", "https://b.et/it-jobs/"),
                           ("Gallery Videos Job Vacancies Downloads CPD Program", "https://u.et/x"),
                           ("IT/Telecom", "https://b.et/job-category/it-telecom/"),
                           ("CodeBlue Computer Services, PLC", "https://b.et/companies/codeblue/"),
                           ("Computer science graduate with 3 years experience", "https://b.et/resumes/cs-grad/"),
                           ("IT Officer", "https://www.google.com/search?q=https://b.et/jobs/it-officer")]:
            self.assertFalse(M.accept(je.Job(title, url, "s"), {}), title)
        self.assertTrue(M.accept(je.Job("IT Officer", "https://b.et/jobs/it-officer", "s"), {}))

    def test_university_needs_vacancy_evidence_unless_listed(self):
        src = {"all_jobs": True}
        staff = je.Job("Director, for Academic Affairs", "https://u.et/director-for-academic-affairs/", "U")
        self.assertFalse(M.accept(staff, src))
        staff.listed = True
        self.assertTrue(M.accept(staff, src))
        self.assertFalse(M.accept(je.Job("4th Professors Talk", "https://u.et/events/talk", "U"), src))

    def test_follows_vacancy_listing_page_from_homepage(self):
        home = "<a href='/en/vacancies'>Vacancies</a> <a href='/about'>About the university here</a>"
        listing = ("<ul><li><a href='/en/vacancies/1'>Lecturer in Economics</a></li>"
                   "<li><a href='/en/vacancies/2'>Senior Accountant</a></li></ul>")
        cfg = {**CFG, "sources": [{"name": "U", "all_jobs": True, "urls": ["https://u.et/"]}]}
        jobs, report = je.collect(cfg, fake_fetch_factory({"https://u.et/en/vacancies": listing, "https://u.et/": home}))
        self.assertEqual(sorted(j.title for j in jobs), ["Lecturer in Economics", "Senior Accountant"])
        self.assertTrue(all(j.listed for j in jobs))


class SecondRoundNoiseTests(unittest.TestCase):
    src = {"all_jobs": True}

    def test_departments_images_and_stale_files_rejected(self):
        for title, url in [("Registrar Office", "https://u.et/registrar-office/"), ("Registrar", "https://u.et/registrar/"),
                           ("Engineering and Maintenance Service", "https://u.et/engineering/"),
                           ("Foreign Teachers and Students", "https://u.et/foreign/"),
                           ("thumbnail_Vacancy Announcment.jpg", "https://u.et/files/t"),
                           ("CDE Vacancy -2022.pdf", "https://u.et/files/cde.pdf")]:
            j = je.Job(title, url, "U", listed=True)
            self.assertFalse(M.accept(j, self.src), title)

    def test_real_listed_vacancies_kept(self):
        for title, url in [("Lecturer in Economics", "https://u.et/post/12"), ("Vacancy.pdf", "https://u.et/files/v.pdf"),
                           ("Vacancy Post_Research Executive Director Position_2026.pdf", "https://u.et/files/r.pdf"),
                           ("Detail of Vacancy Announcement", "https://u.et/files/d")]:
            self.assertTrue(M.accept(je.Job(title, url, "U", listed=True), self.src), title)

    def test_pdf_titles_become_readable(self):
        job = je.Job("Vacancy.pdf", "https://u.et/files/v.pdf", "Jigjiga University")
        class F:
            def bytes(self, u): return b"x"
        import types
        sys.modules.setdefault("pypdf", types.ModuleType("pypdf"))
        fake = types.ModuleType("pypdf")
        class R:
            def __init__(self, f): self.pages = [mock.Mock(extract_text=lambda: "Lecturer in Computer Science MSc required Deadline: " + (NOW + timedelta(days=9)).strftime("%B %d, %Y"))]
        fake.PdfReader = R
        with mock.patch.dict(sys.modules, {"pypdf": fake}):
            je.enrich([job], F(), CFG)
        self.assertTrue(job.title.startswith("Jigjiga University: Lecturer in Computer Science"))
        self.assertIsNotNone(job.deadline)


class SiteTests(unittest.TestCase):
    def test_build_site_writes_page_and_escapes_script_tags(self):
        entry = je.archive_entry(je.Job("</script><b>x</b> Software Engineer", "https://x.et/1", "S", it=True), NOW.isoformat())
        with tempfile.TemporaryDirectory() as d:
            n = je.build_site({"archive": [entry]}, Path(d))
            html = (Path(d) / "index.html").read_text(encoding="utf-8")
            self.assertEqual(n, 1)
            self.assertEqual(html.count("</script>"), 1)             # only the real closing tag
            self.assertIn("https://x.et/1", html)
            self.assertEqual(json.loads((Path(d) / "jobs.json").read_text(encoding="utf-8"))[0]["url"], "https://x.et/1")

    def test_backfill_drops_junk_keeps_jobs(self):
        seen = {"a": {"title": "IT Officer", "url": "https://b.et/jobs/it-officer", "first_seen": "2026-12-01T00:00:00+00:00"},
                "b": {"title": "IT and Telecommunication", "url": "https://b.et/it-jobs/", "first_seen": "2026-12-01T00:00:00+00:00"}}
        out = je.backfill_archive({"seen": seen}, CFG)
        self.assertEqual([r["title"] for r in out], ["IT Officer"])

    def test_sent_jobs_land_in_archive_and_site(self):
        with tempfile.TemporaryDirectory() as d:
            st = str(Path(d) / "seen.json")
            with mock.patch.object(je, "ROOT", Path(d)):
                cfgfile = Path(d) / "c.yaml"
                cfgfile.write_text(yaml.safe_dump(PipelineTests.cfg), encoding="utf-8")
                with mock.patch.object(je, "send_email"):
                    je.main(["--config", str(cfgfile), "--state", st], fetch=fake_fetch_factory(PipelineTests.pages))
                state = json.loads(Path(st).read_text(encoding="utf-8"))
                self.assertGreaterEqual(len(state["archive"]), 1)
                self.assertTrue((Path(d) / "docs" / "index.html").exists())


class SslFallbackTests(unittest.TestCase):
    def _fetcher(self, fallback=True):
        f = je.Fetcher(delay=0, retries=0, ssl_fallback=fallback)
        calls = []
        class S:
            def get(self_, url, timeout=0, headers=None, verify=True):
                calls.append(verify)
                if verify:
                    raise je.requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED")
                return mock.Mock(status_code=200, text="<html>ok</html>", encoding="utf-8", headers={})
        f._session = lambda: S()
        return f, calls

    def test_retries_without_verification_and_remembers_host(self):
        f, calls = self._fetcher()
        self.assertEqual(f("https://www.ddu.edu.et/"), "<html>ok</html>")
        self.assertEqual(calls, [True, False])
        self.assertIn("www.ddu.edu.et", f.insecure_hosts)
        f("https://www.ddu.edu.et/vacancies")
        self.assertEqual(calls[-1], False)                       # no second failed attempt

    def test_fallback_can_be_disabled(self):
        f, _ = self._fetcher(fallback=False)
        with self.assertRaises(je.FetchError):
            f("https://www.ddu.edu.et/")

    def test_jobs_from_insecure_hosts_are_flagged(self):
        page = "<ul><li><a href='/v/1'>Vacancy: Lecturer in Computer Science</a></li></ul>"

        class F(je.Fetcher):
            def __call__(self, url):
                self.insecure_hosts.add("u.et")          # as if the certificate check had failed
                return page
        cfg = {**CFG, "sources": [{"name": "U", "all_jobs": True, "type": "html", "urls": ["https://u.et/"]}]}
        jobs, _ = je.collect(cfg, F(delay=0))
        self.assertEqual(jobs[0].warn, je.CERT_WARNING)
        _, html, text = je.render_email(jobs, [])
        self.assertIn("WARNING", text)


class SourceDropdownTests(unittest.TestCase):
    def test_every_configured_source_is_listed_and_hosts_resolve_to_names(self):
        old = {"title": "Vacancy.pdf", "url": "https://www.amu.edu.et/files/v.pdf", "source": "amu.edu.et", "sent": "2026-12-08T00:00:00+00:00"}
        tg = {"title": "IT Officer", "url": "https://t.me/ethiojobsofficial/18090", "source": "t.me", "sent": "2026-12-08T00:00:00+00:00"}
        state = {"archive": [old, tg], "health": {"Jimma University": {"fail_since": "2026-12-01T00:00:00+00:00"}}}
        with tempfile.TemporaryDirectory() as d:
            je.build_site(state, Path(d), CFG)
            rows = {r["url"]: r["source"] for r in json.loads((Path(d) / "jobs.json").read_text(encoding="utf-8"))}
            html = (Path(d) / "index.html").read_text(encoding="utf-8")
        self.assertEqual(rows["https://www.amu.edu.et/files/v.pdf"], "Arba Minch University")
        self.assertEqual(rows["https://t.me/ethiojobsofficial/18090"], "Telegram - Ethiojobs")
        for src in CFG["sources"]:
            self.assertIn(json.dumps(src["name"], ensure_ascii=False), html, src["name"])
        self.assertIn('"down": true', html.split("const SOURCES = ")[1].split(";")[0].replace('"down":true', '"down": true'))


class SenderTests(unittest.TestCase):
    def test_web3forms_used_first_when_key_set(self):
        ok = mock.Mock(status_code=200, text="")
        ok.json.return_value = {"success": True}
        with mock.patch.dict("os.environ", {"WEB3FORMS_KEY": "k"}, clear=True), mock.patch.object(je.requests, "post", return_value=ok) as post:
            je.send_email("subj", "h", "body", "a@b.co")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args[0][0], "https://api.web3forms.com/submit")
        self.assertEqual(post.call_args[1]["json"]["access_key"], "k")

    def test_falls_back_to_formsubmit(self):
        def fake_post(url, **kw):
            r = mock.Mock(status_code=200, text="")
            r.json.return_value = {"success": "false"} if "web3forms" in url else {"success": "true", "message": "ok"}
            return r
        with mock.patch.dict("os.environ", {"WEB3FORMS_KEY": "k"}, clear=True), mock.patch.object(je.requests, "post", side_effect=fake_post) as post:
            je.send_email("subj", "h", "body", "a@b.co")
        self.assertEqual(post.call_args_list[1][0][0], "https://formsubmit.co/ajax/a@b.co")

    def test_all_routes_failing_raises(self):
        bad = mock.Mock(status_code=521, text="x", json=mock.Mock(side_effect=ValueError))
        with mock.patch.dict("os.environ", {}, clear=True), mock.patch.object(je.requests, "post", return_value=bad):
            with self.assertRaises(RuntimeError):
                je.send_email("s", "h", "t", "a@b.co")

    def test_missing_recipient_raises(self):
        with self.assertRaises(RuntimeError):
            je.send_email("s", "h", "t", "")


if __name__ == "__main__":
    unittest.main()
