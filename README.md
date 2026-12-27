# Kansei

Kansei is a job board for engineering jobs you can do from Japan. Each posting shows the Japanese level it asks for. I'm building it for my own job search in Japan, where I want to quickly find the skills, Japanese level, and work arrangements a role requires.

Live: https://kansei.cloud.run/

## What it does

- Reads postings from Greenhouse, Lever, Ashby, HRMOS, or a job page URL.
- Removes HTML and converts each source into the same posting format, checked with Pydantic.
- Uses OpenAI structured outputs to extract a role summary, specialties, seniority, required skills, Japanese requirements, and remote work policy.
- Processes several postings at a time, limits concurrent requests, and reports failures for individual postings.
- Reports API cost and median and p95 request times.
- Shows the open postings on a public web page with the extracted facts, newest first, filtered by the Japanese they ask for and by specialty. Logged-in users can track postings.

## Run it

You'll need Python 3.13, [uv](https://docs.astral.sh/uv/), Docker, and an OpenAI API key.

```sh
git clone https://github.com/thomaslgrega/kansei.git
cd kansei
cp .env.example .env
# Add your OPENAI_API_KEY to .env
uv sync
docker compose up -d --wait
uv run alembic upgrade head
```

To read one posting, replace the example URL with a real job posting:

```sh
uv run kansei "https://jobs.lever.co/company/posting-id"
```

To read the configured job boards, start with a small limit:

```sh
LLM_MAX_POSTINGS=5 uv run kansei
```

These commands make paid OpenAI API calls. The model, request limits, and timeouts are set in [config.py](src/kansei/config.py).

The boards are rows in the `boards` table, and the migrations start it with thirteen defaults. `BOARDS` replaces the table for one run, so `BOARDS='["lever:mujininc"]' uv run kansei` fetches postings from one board and `BOARDS='[]'` fetches none. Company names are still filled for the table's boards, as described below.

Each board's company name comes from its ATS: the `name` field of the Greenhouse board API (`https://boards-api.greenhouse.io/v1/boards/{token}`), the `<title>` of the Lever board page (`https://jobs.lever.co/{token}`), the company name from the GraphQL query that Ashby's hosted jobs page makes (`https://jobs.ashbyhq.com/api/non-user-graphql`), or the heading of the HRMOS board page (`https://hrmos.co/pages/{token}/jobs`) without its trailing `すべての求人一覧` or `求人一覧`. The ingest fetches a name only for a board that doesn't have one yet and never overwrites a name. One Ashby request gives both the name and the logo. When the fetch fails, the name stays empty, the page shows the token, and a run tries again a day later. Each run prints how many names and logos it found per source and why the rest failed, such as `ashby names: 104 found, 896 failed (HTTP 429: 896)`. A run fills names and logos for at most 1,000 boards (`NAME_AND_LOGO_BOARDS_PER_RUN`), those never tried first, so after a large discovery run they take several hours to fill in. Boards given only in `BOARDS` have no row, so they get no name.

`uv run kansei-remove-board greenhouse:example` takes a junk board off kansei. The board stays in the table marked `removed`, so nobody can follow or add it again, and every follow of it is deleted. The ingest stops fetching it. Its postings and tracked rows stay, so users keep their notes, and the postings leave the lists two days after the ingest last saw them, like any closed posting. Nothing restores a removed board.

The default boards are companies that hire, or could hire, engineers in Japan. A board stays in the table when it has no Japan roles yet: fetching it costs one request a day, and nothing reaches the model until a posting passes the filter. A posting reaches the model when its title is an engineering role and its location is in Japan (the country, a major city or a prefecture, in English or Japanese) or is remote without naming another place (`Remote`, `Anywhere`, `Worldwide`, `Global`, `APAC`, `Asia`). An Ashby posting's location is its primary location and then its secondary ones, joined with ` / `, so `San Francisco / Tokyo` counts. `Remote, Japan` and `Osaka` count; `Remote - USA` doesn't. HRMOS has no API: the ingest reads every page of the board, then opens job pages of the jobs whose headline on the board names an engineering role, at most four requests to hrmos.co at a time and 1,000 job pages a run (`HRMOS_PAGES_PER_RUN`). Jobs it hasn't opened before and jobs whose headline changed go first, taken in turn across boards, and the pages opened longest ago fill the rest. The `hrmos_pages` table records each page opened. A posting whose page isn't opened stays as it was last saved and isn't sent to the model that run, and a new one past the cap waits for a later run, with its board read every hour until then. A job page that fails counts as one invalid job, and the rest of the board is kept. A job page's `JobPosting` ld+json gives the title, the posted date, the description sent to the model, and the location, each place's region and locality such as `東京都 港区`. An HRMOS posting counts as engineering when its headline or its title does, and one that names no location counts as in Japan. The filter errs toward sending: a wrong guess costs one extraction, a missed posting is never seen. The eval sets are frozen with the same rule, so their scores describe the postings the ingest extracts.

Every run stores the fetched postings in Postgres, which runs locally from `compose.yaml`. A posting is identified by its URL, so running again updates the same rows: `first_seen_at` keeps the day it first appeared and `last_seen_at` moves to the latest run. `LLM_MAX_POSTINGS=0 uv run kansei` fetches and stores postings without calling the model, and reports how many would be sent.

Extractions are stored too, with the exact text the model read. A posting is sent to the model only when its text, the model or the prompt has changed since it was last extracted, so running again costs nothing for postings that haven't changed. `kansei-eval run` doesn't use this cache: every eval run calls the model, because repeated runs are how run-to-run variation is measured.

## Evaluation

I label postings by hand and compare the model's answers with those labels. Seniority, Japanese requirements, and remote policy are scored by field. Required skills are scored with precision, recall, and F1, using exact skill names. Specialties are scored two ways: whether the model's set matches mine exactly, and precision and recall for each specialty.

Each posting is saved as the exact text sent to the model. Freezing more postings adds new ones without changing existing text. The labeling rules live in [llm.py](src/kansei/llm.py), so the model and I use the same definitions. Each run saves its answers and a hash of the instructions and schema, with a copy of that prompt saved separately.

### Current results

As of October 1, 2026, the development set has 24 labeled postings with 104 required skill names. After reviewing errors, I changed two rules: split slash-joined software names into separate items, and leave out a bare "Shell" because it doesn't name a specific shell.

| Prompt | Skills F1 in each run |
| --- | --- |
| Before the rule changes (`a6e2b6c3`) | 93.1%, 92.8% |
| After the rule changes (`a56fba4b`) | 98.6%, 100.0%, 100.0% |

These are micro-F1 scores: matches, extra names, and missed names are counted across all 24 postings before calculating the score. I repeat runs to see how much the model's answers vary.

These postings helped shape the rules, so these scores show improvement on the development
set. They don't show how well the rules work on new postings. That's what the test set is
for.

### Test set

Twelve postings from four companies the rules were never written against: Mujin, Databricks, Datadog and PayPay Card, three from each. The postings were committed before I labeled them, and the labels were committed before any model run. The prompt was scored on them once, with three runs of `a56fba4b`.

| Set | Postings | Skills F1 in each run |
| --- | --- | --- |
| Development | 24 | 98.6%, 100.0%, 100.0% |
| Test | 12 | 94%, 94%, 94% |

In every run, the other fields matched my labels on 12 of 12 postings. Postings with a skills disagreement, out of 9 posting-runs per company: Mujin 0, Datadog 0, Databricks 1, PayPay Card 3.

The biggest cause of the gap was a case the rules didn't decide: whether hardware vendors count as required skills. Rescored with those vendors labeled the way the rule now says, the same three runs score 99%, 99%, 99%.

This is the number I report for `a56fba4b`. If I change a rule because of these errors, these 12 become development postings, and the next test number needs new postings.

### After the test set

I turned the test-set errors into four rule sentences: named hardware counts as a skill, a
required certification counts as the product it names, a company-wide hybrid statement means
hybrid, and Sr./Jr. mean senior and junior. Those decisions came from the 12 test-set
postings, so they are development postings now, and the development set has 36.

| Prompt | Postings | Skills F1 in each run |
| --- | --- | --- |
| `a56fba4b` | 24 | 98.6%, 100.0%, 100.0% |
| `c876fc21` | 36 | 99.0%, 99.0%, 99.0% |

The remaining errors are skills not being split (e.g. "MATLAB/Simulink" vs "MATLAB, Simulink") and ETL being added even though it is a process and not a tool. These errors are run-to-run variations.

`c876fc21` has no test number yet. The next one needs postings from companies the rules haven't seen, frozen and labeled before the next change I report.

### Saved data and commands

The repo includes:

- `evals/manifest.jsonl`: posting URLs, titles, text lengths, SHA-256 hashes, freeze dates, and development or test split.
- `evals/labels.jsonl`: my labels.
- `evals/prompts/`: saved instructions and schemas.
- `evals/runs/`: model answers from each run.

The full posting text stays in a local, gitignored file, `evals/postings.jsonl`. It isn't published because the employers wrote it. Tests check that the local text matches the manifest and that development runs contain no test-set postings.

To check the saved results without making API calls:

```sh
uv run kansei-eval score
uv run kansei-eval compare a6e2b6c3 a56fba4b
```

With the local posting text and labels, you can make a new model run:

```sh
uv run kansei-eval run
uv run kansei-eval score
```

The `run` command makes paid API calls. Cloning the repo gives you the saved results, but not the full posting text needed to repeat those calls.

## API

`uv run fastapi dev` serves a JSON API under `/api` at http://127.0.0.1:8000, with interactive documentation at `/docs`.

- `GET /api/postings` lists what the postings page shows: postings that pass the candidate rule, were seen on their board in the last two days, and have an extraction for the configured model and prompt. Each appears once, with the facts from its newest extraction, newest first seen first, then by id. Filter by board with `token`. It returns 50 postings for `page`, along with the `total` under the filters, the `page` it served, and `checked_at`, the newest `last_seen_at` among them that wasn't pasted. A page past the end serves the last page, and one that is zero, negative or not a number serves page 1. The candidate rule runs in Python, so a SQL limit would cut before it: the query reads the few columns the rule needs for every posting, then the facts for the page alone.
- `GET /api/postings/{id}` returns one posting with its newest extraction for the configured model and prompt, or `null` if it hasn't been extracted.
- `POST /api/signup` and `POST /api/login` take `{"email", "password"}`. Passwords need at least 15 characters and are stored as Argon2id hashes. Signup and login set an `HttpOnly`, `Secure`, `SameSite=Lax` session cookie that lasts 14 days.
- `GET /api/me` returns the logged-in user, or 401. `POST /api/logout` deletes the session on the server, so a copied cookie stops working.
- `GET /api/me/tracked` lists the postings you're tracking, newest first. `POST /api/me/tracked` takes `{"posting_id", "stage", "note"}`, `PATCH /api/me/tracked/{id}` changes the stage or note, and `DELETE /api/me/tracked/{id}` stops tracking a posting. Stage is one of `saved`, `applied`, `interviewing`, `offer`, `rejected`, and Postgres enforces it too. Another user's tracked posting returns the same 404 as one that doesn't exist.

## Web app

The frontend is a Vite + React + TypeScript app in `web/`. FastAPI serves the built app from the same origin as the API, so the session cookie works with no CORS setup.

```
cd web && npm install
npm run dev     # http://localhost:5173, proxies /api to the API on port 8000
npm run build   # writes web/dist, which uv run fastapi dev serves at http://127.0.0.1:8000
```

## Deploy

Kansei runs on Google Cloud in Tokyo (`asia-northeast1`). The web app is a Cloud Run service built from the `Dockerfile`: a Node stage builds `web/dist`, a uv stage builds the virtual environment, and the final image runs `fastapi run` on the `PORT` Cloud Run sets (8080). Postgres 18 runs on Cloud SQL.

- The service runs as its own service account, `kansei-web`. It has the Cloud SQL Client role and can read one secret, `database-url`. It holds no OpenAI key, because the web app never calls the model.
- The app connects to Cloud SQL through the Unix socket Cloud Run mounts at `/cloudsql/`. The database has no authorized networks, so the only way in is through IAM.
- `DATABASE_URL` comes from Secret Manager, pinned to a version. Changing the password means adding a version and deploying with it.
- Scaling is 0 to 1 instances: the database accepts 25 connections and each process pools up to 15. A cold start takes about 6.53s.
- Images are built for `linux/amd64` and tagged with the commit.
- The ingest is a Cloud Run job, `ingest`, from the same image, running `kansei`. Cloud Scheduler starts it every hour on the hour (`0 * * * *`) as `kansei-scheduler`, which can run that one job and nothing else. The trigger is still called `ingest-daily`, from when it ran once a day.
- The job runs as `kansei-ingest`: Cloud SQL Client, plus read access to `database-url` and `openai-api-key`. It's the only identity that can read the OpenAI key, and that key isn't used anywhere else.
- `LLM_MAX_POSTINGS=300` caps the pending extractions sent to the model per run. Extractions are cached on (posting, text hash, model, prompt hash), and already-extracted candidates don't count toward the cap, so a run only pays for pending extractions. The first run extracted 187 of 189 candidates for $0.06.
- `LLM_DAILY_LIMIT=300` caps the extractions created in the last 24 hours, across runs. A run sends at most the smaller of `LLM_MAX_POSTINGS` and what the daily limit has left, so a burst of new boards can't spend the month's OpenAI budget in a day. The OpenAI billing cap stays the last line of defense.
- Only one ingest run works at a time. A run holds a Postgres advisory lock until it ends, and one that starts while another holds it says so and exits successfully, before it fetches anything. Without the lock, two runs triggered for the same hour would send the same postings to the model, and the second insert would hit the unique constraint on extractions and lose its batch. Postgres drops the lock when the run's connection closes, so a run that crashes or is killed doesn't block the next one.
- The release script deploys the ingest job with a 50-minute task timeout and no retries, so a run is gone before the next hourly one starts. Greenhouse allows 500 requests a minute from one address and answers 429 past that, so a run spaces all its Greenhouse requests to 480 a minute, about 16 minutes for 7,700 board reads. `jobs.ashbyhq.com`, where Ashby's names and logos come from, answers 429 past about 100 requests a minute, so a run sends it 90 a minute, about 11 minutes for 1,000 boards. The caps on HRMOS job pages and on names and logos per run help a run end in time once discovery adds thousands of boards. Keep the timeout under the scheduler interval.
- The ingest job has 1 GiB of memory, set by hand, since the release script leaves it alone. A run keeps only each board's candidates once it has read the board, and drops each parsed HRMOS listing page before it waits for the next. A replay of 11,718 boards, from samples of real HRMOS, Ashby and Greenhouse boards, peaked at 466 MiB, about 58 MiB of it the samples themselves. That covers only the board reads, not names and logos, HRMOS job pages or posting texts.

- Discovery is a second Cloud Run job, `discover`, from the same image, running `kansei-discover`. It reads the board hosts' parts of Common Crawl's URL index files from `data.commoncrawl.org`, with range requests, and puts every board that answers on kansei, with the crawl it was found in and no name or logo, which the ingest fills in. It saves each crawl as it finishes it and records the crawls it read in full, so a weekly run with no new crawl ends after one request, and a crawl that failed partway is read again next time, with the report naming the hosts that failed. Lever blocks Common Crawl's crawler, so discovery finds no Lever boards. The first run reads the newest 12 crawls. It never calls the model. Its Greenhouse probes keep the same 480 a minute, about 20 minutes for the first run. `kansei-discover --dry-run` probes and prints the counts without writing anything. The report counts failed probes by reason, such as `HTTP 404: 92`.
- The release script deploys the discover job with a 24-hour task timeout and no retries. The job itself, with its service account, `DATABASE_URL` secret and Cloud SQL instance, and its weekly Cloud Scheduler trigger are created by hand.

Release order: migrations first, as a Cloud Run job from the same image, then the service, then the ingest and discover jobs.

```sh
scripts/release.sh
```

The script refuses to run with uncommitted changes, because the image is tagged with the commit. It stops if the discover job hasn't been created yet, and it checks that the ingest and discover jobs ended up on the new image.

## Tests

```sh
uv run pytest
uv run ruff check .
```

The tests cover parsing, validation, the code around model calls, cost calculations, and evaluation scoring. Model answers are checked through the evaluations above.

## What's next

Kansei is a web app with a public postings page, open signup, and per-user tracked postings and followed companies, deployed on Cloud Run with Cloud SQL. Next is a demo account.
