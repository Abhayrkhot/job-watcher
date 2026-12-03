# Source Policy

This personal job watcher uses documented public APIs, provider-approved API keys,
user-configured native alerts, and the unauthenticated endpoints that companies'
public careers pages load (see "Career-site endpoints" below). It does not scrape
sites that require login, use authenticated browser sessions or cookies, evade
access controls or rate limits, rotate proxies, or solve CAPTCHAs.

This is an engineering policy, not legal advice. Provider terms can change and must
be reviewed before adding a source.

## Enabled Sources

| Source | Access basis | Constraints |
| --- | --- | --- |
| Greenhouse | Public Job Board API GET endpoints | Published jobs only |
| Lever | Public Postings API GET endpoints | Published jobs only |
| Ashby | Public Job Postings API | Published jobs only |
| SmartRecruiters | Public Posting API | Maximum 8 concurrent and 10 requests/second |
| Recruitee | Public unauthenticated Careers Site API | Published offers only |
| Workable | Documented public account jobs endpoint | Published jobs; reviewed accounts only |
| RSS/Atom/JSON feeds | Publisher-provided public feed | Explicit review and allowlist required |

## Career-site endpoints

Enabled on 2026-11-20 by the owner's decision, so the watcher can see the roughly
two thirds of new-grad roles that are posted on these systems. Each endpoint is the
one the company's own public careers page calls, without login or cookies, and is
read at the cadence of the watcher's normal polling.

| Source | Endpoint | Constraints |
| --- | --- | --- |
| Workday | `POST https://<tenant>.wdN.myworkdayjobs.com/wday/cxs/<tenant>/<site>/jobs` and the matching job detail GET | 20 newest postings per page, at most 5 pages; details only for new IDs; per shared host, at most 3 requests at a time 0.35 s apart (1 at a time 5 s apart on wd3 and wd103), and nothing more to that host for the run after a 429 |
| Oracle Recruiting Cloud | `GET /hcmRestApi/resources/latest/recruitingCEJobRequisitions` and `...JobRequisitionDetails` | 50 newest per poll; details only for new IDs |
| BambooHR | `GET https://<company>.bamboohr.com/careers/list` and `/careers/<id>/detail` | Details only for new IDs |
| Rippling | `GET https://api.rippling.com/platform/api/ats/v1/board/<slug>/jobs` | Details only for new IDs |
| JazzHR | `GET https://app.jazz.co/feeds/export/jobs/<company>` (syndication XML) | One request per poll |
| Jobvite | `GET https://jobs.jobvite.com/<company>/jobs` and the job page (HTML) | Details only for new IDs |
| SimplifyJobs lists | `listings.json` from the public New-Grad-Positions and Summer2027-Internships GitHub repos | Conditional GET with gzip; board discovery at most daily; new-grad list at most every 15 minutes |

All readers share the global limits: 8 concurrent requests, at most 25 detail
fetches per board per poll, and the first poll of a board records existing IDs,
fetching details only for postings its list dates within the last day. Taleo, SuccessFactors, and Avature boards are not
polled, and Eightfold and Jibe only for the companies listed below.

### iCIMS and UKG

Enabled on 2026-11-28 by the owner's decision. Boards on these systems are found the
same way as the others (Simplify harvest, Jobright discovery) and read at the normal
polling cadence, with no login or cookies and an honest User-Agent.

| Source | Endpoint | Constraints |
| --- | --- | --- |
| iCIMS | `GET https://<portal>.icims.com/jobs/search?ss=1&in_iframe=1` (the careers portal's search page), then `GET /jobs/<id>/job?in_iframe=1` for new IDs, reading its schema.org `JobPosting` | One search page per poll (a second only when every job on the first is new); quiet boards every 20 minutes; job pages only for new IDs whose title passes the filter |
| UKG (UltiPro) | `POST https://<host>/<tenant>/JobBoard/<board>/JobBoardView/LoadSearchResults` (the JSON the job board page loads, newest first), then `GET .../OpportunityDetail?opportunityId=<id>` for new IDs | 50 per page, at most 3 pages while they hold postings from the last two days; details only for new IDs |

Avature was reviewed the same day and is not polled: its career sites list jobs
alphabetically a few at a time and their feeds show the oldest jobs, so finding a new
posting would mean paging through every job on every poll.

### Jobright lists (employer discovery)

Enabled on 2026-11-28 by the owner's decision. Jobright's public GitHub lists name
many employers that SimplifyJobs never lists. They are used only to learn which
employers are hiring; their links point to jobright.ai, which is never read.

| Source | Endpoint | Constraints |
| --- | --- | --- |
| Jobright lists | `README.md` from the public `jobright-ai/2026-Software-Engineer-New-Grad` and `jobright-ai/2026-Data-Analysis-New-Grad` GitHub repos | Conditional GET at most hourly; only rows from the last two days and US locations |
| Employer lookup | For each employer the watcher doesn't poll: GET of the homepage Jobright names and of at most one careers page it links to, then the public Greenhouse, Lever, and Ashby list endpoints under up to three guesses of the employer's board name | At most 8 employers an hour, each looked up once (an employer not found is retried after a week); no login, cookies, or JavaScript; honest User-Agent; 10 s timeout and 3 MB cap per page; a name guess counts only if that board lists the same role |

A board found this way is added to the registry and polled like any other. The
posting that led to it is read once from that board (Greenhouse, Lever, and Ashby)
and alerted if it is recent and passes the filter.

### Big-tech career sites

Enabled on 2026-11-27 by the owner's decision. These companies run their own career
sites instead of a shared ATS. Each is read the way its public careers site serves
it, with no login or cookies and an honest User-Agent, at the watcher's normal
polling cadence (one board per company).

| Company | Endpoint | Constraints |
| --- | --- | --- |
| Amazon | `GET https://www.amazon.jobs/en/search.json` (US; software development, machine learning science, data science; newest first) | 100 per page, at most 3 pages while they hold postings from the last two days; the list carries full postings, so no detail calls |
| Google | `GET https://www.google.com/about/careers/applications/jobs/results/` (US, early career, newest first); job data is embedded in the page | 20 per page, at most 3 pages; no detail calls |
| Apple | `GET https://jobs.apple.com/en-us/search` (US, newest first), then `GET /en-us/details/<id>/<title>` for new IDs; data is embedded in each page | 20 per page, at most 3 pages; job pages only for new IDs whose title passes the filter |
| Meta | `GET https://www.metacareers.com/jobs/sitemap.xml`, then `GET /profile/job_details/<id>/` for new IDs, reading the schema.org `JobPosting` | Sitemap once per poll; job pages only for new IDs, at most 25 per poll |
| Qualcomm (Eightfold) | `GET https://careers.qualcomm.com/api/pcsx/search` (US, newest first) and `/api/pcsx/position_details` | 10 per page; requests 10 s apart, at most 2 pages and 4 details per poll (it answered 429 to back-to-back pages); details only for new IDs; other Eightfold sites 2 s apart |

### Watchlist companies (2026-12-03)

Enabled on 2026-12-03 by the owner's decision: the watcher must cover every big tech
company, AI lab, and startup on `bootstrap/watchlist.json`, not only those that appear
on Simplify's lists. Same rules as above: what the public careers site itself calls,
no login or cookies, honest User-Agent, normal polling cadence, one board per site.

| Source | Endpoint | Constraints |
| --- | --- | --- |
| Eightfold PCSX (Microsoft, Lam Research, Ford, John Deere) | `GET https://<careers host>/api/pcsx/search` (US, newest first) and `/api/pcsx/position_details` | As Qualcomm. Microsoft answers 429 to a burst (on 2026-11-27 every request; on 2026-12-03 the second of two requests seconds apart, and normally again a minute later), so its requests are 15 s apart, one list page and two details per poll, and detail reads stop for the run at the first 429 |
| Eightfold apply/v2 (Netflix) | `GET https://explore.jobs.netflix.net/api/apply/v2/jobs` (US, newest first) | 10 per page, at most 5 pages while they hold recent postings; the list carries the description, so no detail calls |
| Jibe (AMD, Rivian, GitHub, Garmin, DocuSign, Costco) | `GET https://<careers host>/api/jobs?location=United States&sortBy=posted_date&descending=true` (the JSON the site's search page loads) | One request of 100 per poll; the list carries the description |
| Gem (Groq, Retool, Bilt) | `GET https://api.gem.com/job_board/v0/<board>/job_posts/` (Gem's public Job Board API) | One request per poll; the list carries the description |
| Phenom careers sites (lookup only) | `POST https://<careers host>/widgets` with the site's own `refineSearch` body, 50 jobs | Run by hand from `tools/watchlist.py find`, only to read which ATS (iCIMS, Workday, ...) the jobs apply through; that board is then polled like any other. Phenom itself is not polled: its search ignores the date sort |
| Watchlist lookups (`tools/watchlist.py find`, run by hand) | GET of the company's careers pages (`/careers`, `careers.<domain>`, `jobs.<domain>`, homepage), its Jibe search API, its Phenom search, then the public Greenhouse, Ashby, Lever, and Gem list endpoints under up to three guesses of its board name, with the board's own name or website page | 10 s timeout and 3 MB cap per page; 8 companies at a time; a guessed board counts only when its own name or website is the company's |

### VC portfolio job boards (board discovery)

Enabled on 2026-12-03 by the owner's decision, so new startups and AI labs are found
without waiting for Simplify to list them. Venture firms' portfolio job boards run on
Getro and call its public search API; it is read only to learn which company boards to
poll. Getro's own listings are never alerted, and Getro links to LinkedIn are ignored.

| Source | Endpoint | Constraints |
| --- | --- | --- |
| Getro | `POST https://api.getro.com/api/v2/collections/<network>/search/jobs` for Accel, General Catalyst, Khosla, Insight, Thrive, Menlo, GGV, 8VC, NFX, and (added the same day for small AI and deep-tech companies) SV Angel, Lux, FirstMark, Foundation Capital, Innovation Endeavors, Madrona, Scale Venture Partners, Headline, and Lerer Hippeau, filtered to entry-level and associate US software, data, and IT jobs | Each network at most every 3 hours; 20 per page, at most 15 pages, back to two weeks; excluded companies and deny-listed boards are skipped |

### Ashby job pages (2026-12-03)

Enabled on 2026-12-03 by the owner's decision. Some companies turn Ashby's public
posting API off while their jobs.ashbyhq.com page still lists their jobs (Whatnot,
EvenUp, Augment, Chainlink Labs, Cherry).

| Source | Endpoint | Constraints |
| --- | --- | --- |
| Ashby job pages | Only after the posting API answers 404: `GET https://jobs.ashbyhq.com/<board>` (the job list in the page's own data), then `GET https://jobs.ashbyhq.com/<board>/<job id>` for each new ID whose title passes (description and schema.org `datePosted`) | Same cadence as other Ashby boards; job pages only for new IDs, at most 25 a poll; a board whose page is gone too keeps the 404 and goes through the missing-board handling |

### Small labs and startups (2026-12-03)

Enabled on 2026-12-03 by the owner's decision: small labs and startups, where few people
apply, rarely reach Simplify's lists. Each source is public, read without login or
cookies with an honest User-Agent; the two discovery sources are never alerted.

| Source | Endpoint | Constraints |
| --- | --- | --- |
| YC company jobs pages | `GET https://www.ycombinator.com/companies/<slug>/jobs` (allowed by robots.txt), then the page of each new job (its schema.org `JobPosting` and YC's experience and visa fields) | Quiet boards hourly; at most 60 YC boards a run; job pages only for new IDs listed in the last two days whose title passes; YC's "US citizen/visa only" counts as no sponsorship |
| YC directory (discovery) | `GET https://yc-oss.github.io/api/companies/hiring.json` (a public GitHub Pages mirror of YC's directory) | Conditional GET hourly (the mirror is rebuilt about once a day, so most answers are 304); active US or remote companies with at most 300 people and a tech tag become YC boards, unless the registry already has the company |
| Hacker News "Who is hiring" (discovery) | `GET https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring` and `/api/v1/items/<id>` (HN's public Algolia API) | Twice a day; threads from the last 65 days; only links to job boards the watcher reads are kept |

Consider-hosted boards (Sequoia, Kleiner Perkins, Lightspeed, Bessemer, GV, Felicis)
need a session token from the page, so they are not read.

## Posting pages for Simplify backstop jobs

Enabled on 2026-11-25 by the owner's decision. A SimplifyJobs listing has no job
description, so postings on systems the watcher does not poll (SuccessFactors, Avature,
custom career sites) were mailed without the experience, clearance, or sponsorship
checks. For those jobs the watcher now reads the posting page itself.

| Source | Endpoint | Constraints |
| --- | --- | --- |
| Posting page | `GET` of the apply URL that the Simplify listing links to | Only new jobs that already pass every other filter; one GET per job, never repeated once mailed; at most 12 pages per run and 4 at a time; 10 s timeout and 3 MB cap; no login, cookies, or JavaScript; honest User-Agent; a page that cannot be read leaves the job as it was |
| Detail endpoint instead of the page | For Workday, Oracle Recruiting, BambooHR, and Workable apply URLs, whose pages render only with JavaScript: the same public job-detail endpoint listed above (Workable: `GET https://apply.workable.com/api/v2/accounts/<account>/jobs/<code>`, which its careers page calls) | Same limits as the page read; Workday requests go through the shared per-host pacing |

The schema.org `JobPosting` JSON-LD that most career pages embed for search engines is
read first; otherwise the page's visible text, cut off where the application form
starts. Pages are never crawled for other jobs, and their text is not stored.

## Optional Approved Sources

- Jobicy: its documented public API is queried with `geo=usa` every six hours.
  Job links retain Jobicy attribution, and listings are never republished.
- Adzuna: API key required. Personal research is permitted; default limit is 250
  calls/day. The connector makes at most 96 calls/day and includes attribution.
- Jooble: API key approval required. Only the REST API is called at a conservative
  15-minute cadence; its website is never crawled or automated.
- Recruitee: its documented unauthenticated Careers Site API may be added when a
  relevant active board is available for validation.
- LinkedIn and Jobright: native alerts only. No crawling, browser automation, cookie
  reuse, or private API calls.

## References

- https://developers.greenhouse.io/job-board
- https://github.com/lever/postings-api
- https://developers.ashbyhq.com/docs/public-job-posting-api
- https://developers.smartrecruiters.com/docs/endpoints
- https://developers.smartrecruiters.com/docs/rate-limiting
- https://docs.recruitee.com/reference/intro-to-careers-site-api
- https://workable.readme.io/reference/jobs-1
- https://jobicy.com/jobs-rss-feed
- https://developer.adzuna.com/docs/terms_of_service
- https://jooble.org/api/about
- https://jooble.org/info/terms
- https://www.linkedin.com/help/linkedin/answer/a1341387
