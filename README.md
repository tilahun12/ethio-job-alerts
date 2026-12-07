# Ethiopia IT Job Alert Engine

Every 3 hours (or daily; you choose) it checks Ethiopian job boards, Telegram job channels, and ~30 university/college sites,
keeps only IT jobs (computer science, software engineering, information systems, ICT, networks,
data, cybersecurity, web/mobile development, IT support, Amharic keywords too), and e-mails you
**only the jobs it has not told you about before**.

## Free setup (about 10 minutes, no server needed)

You only need the address that should receive the alerts. No Gmail password is required.

1. **Create a private GitHub repository** and upload everything in this folder (keep `.github/workflows/`).
2. In the repo go to **Settings > Secrets and variables > Actions > New repository secret** and add one secret:
   `ALERT_TO` = the address that should receive the alerts.
3. Open the **Actions** tab > "Ethiopia IT job alerts" > **Run workflow**.
4. **Activate once:** the free relay (formsubmit.co) e-mails that address an activation link on the first run.
   Open it (check Spam) and click Activate. Later runs deliver straight to the inbox, daily at 08:00 Addis time.

If FormSubmit is down, get a free Web3Forms key (enter your address at web3forms.com; the key is e-mailed
to you) and add it as secret `WEB3FORMS_KEY`.

Optional upgrade: add secrets `GMAIL_USER` and `GMAIL_APP_PASSWORD`; the engine then sends through Gmail itself
(nicer HTML layout, no third party).

## Check which sources work

```bash
pip install -r requirements.txt
python job_engine.py --check       # table: reachable? pages scanned? IT matches?
python job_engine.py --dry-run     # writes preview.html (the e-mail) without sending
```

University site addresses in `sources.yaml` were written from known domain patterns and could not be
tested live while building this. Run `--check`; for any site showing `NO` or 0 scanned, open its
website, find the real vacancy/announcement page, and put that URL in `urls:`. Dedicated vacancy pages
give far better results than homepages.

## Tuning

* `sources.yaml` > `keywords` / `case_sensitive_keywords` decide what counts as an IT job.
* `exclude` drops tenders, scholarships, courses. `max_age_days` ignores old posts.
* Add a source: copy a line under `sources:`. Use `type: telegram` for `https://t.me/s/<channel>`.
* Sites that publish vacancies only as PDFs or images cannot be read by the link scanner; the
  Telegram channels and job boards usually repost those.
* Tests: `python -m unittest discover -s tests`

## How it works

`auto` sources try the WordPress API, the `/feed/` RSS, and a link scan of each page; results are
merged, filtered, de-duplicated by URL, compared with `state/seen.json`, and mailed. The state file is
only updated after the e-mail is sent successfully, so a failed send never loses jobs. The footer of each
e-mail lists sources that could not be reached.

## Advanced features

* **Parallel + polite:** sources are scraped 8 at a time; requests to the same website stay 1 second apart.
* **Change detection:** unchanged pages (HTTP 304) are skipped. Speed settings are under `defaults:` in `sources.yaml`.
* **Source memory:** probes for WordPress/RSS that keep failing are paused for a week; sources dead for 7+ days are retried once a day.
* **Deadlines:** read from titles, pages and Telegram posts, including Ethiopian-calendar dates (Tahsas 15, 2018 / Amharic months) and "within 7 working days". Expired jobs are never e-mailed.
* **Job details:** each new job's page (or PDF, with `pypdf`) is opened for deadline, location, qualification and positions.
* **Duplicates:** the same vacancy on several sites is sent once ("Also on: ..."), preferring the official university site; reposts on other days are caught too.
* **Ranking:** edit `ranking:` in `sources.yaml`; IT jobs, your keywords, close deadlines and fresh posts come first.
* **Health alerts:** the e-mail footer warns when a source has been unreachable for 5+ days or silent for 14+ days.
* **No lost jobs:** if sending fails, jobs stay in a pending queue and go out on the next run.
