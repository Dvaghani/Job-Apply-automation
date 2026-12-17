# Job Apply Automation (jobpipe)

jobpipe finds jobs, scores how well each one fits you, writes a tailored
resume and cover letter for the ones you approve, and fills in application
forms. You run all of it from one local web page.

```
find jobs → filter → AI fit score → you approve
    → tailored resume + cover letter → fill the form (Apply or the extension)
```

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[browser]"
playwright install chromium
jobpipe dashboard --open
```

The first time, the dashboard opens **onboarding**:

1. It shows which AI it can use on this machine (Claude Code, Antigravity,
   an Anthropic API key or a Gemini API key). Pick one.
2. Upload your resume (PDF, DOCX, TXT, Markdown or JSON), or paste it.
3. Check what was read from it, fix anything, and save.

That creates `config.yaml`, `resume.json` (your master resume),
`profile.md` (used for scoring) and `applicant.yaml` (your details for
forms). All of these stay on your machine and are gitignored.

**Optional: nicer resume PDFs.** Install TeX Live and resumes are built
with LaTeX; without it they are built from HTML.

```bash
sudo dnf install texlive-scheme-medium                           # Fedora
sudo apt install texlive-latex-recommended texlive-fonts-extra   # Debian/Ubuntu
```

## Daily use

```bash
jobpipe dashboard --open
```

1. **Run**: fetches new jobs and scores them.
2. **Review**: open the review page, read the score and the reason, and
   approve or reject each job.
3. **Tailor**: writes a resume and cover letter for every approved job, or
   tick jobs in the list and press **Tailor selected** to tailor only those.
   Several jobs are tailored at once (**Parallel workers** in Settings), and
   each job shows up as **just tailored** the moment it is done.
4. **Check the documents**: **Edit resume** and **Edit cover letter** on
   each job, and **Add skills** to add words from the posting you really
   have.
5. **Apply**: let **Apply** fill and send the forms, or open the form in
   your own browser and fill it with the extension.

Apply, Open & fill form and jobpipe's browser can run while Ingest, Score
or Tailor is busy, so you can apply to finished jobs while others are
still being tailored.

To fetch and score every morning, add a cron job:

```
0 8 * * *  cd ~/Job-Apply-automation && .venv/bin/jobpipe run
```

## The dashboard

`jobpipe dashboard` serves a page at `http://127.0.0.1:5000`.

- **Buttons** for every command (Run, Ingest, Score, Tailor, Apply,
  Doctor …), with their options, and a console that shows the output live.
- **Counts** by status across the top.
- **Approved jobs**, each with Score, Tailor, Edit resume, Edit cover
  letter, Add skills, Apply, Open & fill form, Mark applied and Reject.
- **Add a job by hand**: paste a job you found yourself (company site,
  referral, LinkedIn post), or choose **Unsolicited application** to write
  to a company with no posting. It goes straight to approved.
- **Answer a form question**: paste a question from any application form,
  pick the job, and get an answer from your resume and that posting.
- **Review** (`/review`): every scored job, best first. Jobs below your
  minimum score are in their own **Below** tab.

### Settings

`/settings` edits everything you need without opening `config.yaml`.
Changes are used as soon as you save.

- **AI model**: backend and model (see below).
- **Job search**: each source has its own card with an on/off switch, its
  search terms, and a **Probe** button that shows how many jobs a term
  finds.
- **Filters**: title words to include or exclude, locations, remote only,
  minimum salary, maximum age, and the minimum score for review.
- **Writing style**: tone, your own instructions, and your own stories
  (see below).
- **Resume style**: the layout new resumes get.
- **Applying**: how Apply behaves (see below).
- **Your details**: name, email, phone, address, postal code, city,
  country, links and current job, used on every form.
- **Your documents**: upload your Arbeitszeugnis, certificates and similar
  files once. They are attached wherever a form asks for "Zeugnisse",
  "Weitere Anhänge", "Anlagen" or "Other documents", one per field when
  there are several fields.

The previous `config.yaml` is kept as `config.yaml.bak` on every save.

## AI models

| Backend | Needs | Good for |
|---|---|---|
| `claude-cli` | Claude Code installed and signed in | Claude Pro or Max: runs on your subscription, no key |
| `antigravity` | Antigravity CLI (`agy`) signed in | Gemini on a Google account, no key |
| `api` | `ANTHROPIC_API_KEY` | Anthropic API billing |
| `gemini` | `GEMINI_API_KEY` | A Gemini API key |

Pick the backend and model in **Settings → AI model**. The model list is
loaded from the provider; **auto** picks the newest suitable model, and
**Custom id…** lets you type any model id. **Parallel workers** sets how
many jobs are scored and tailored at once (default 4).

## Finding jobs

Turn sources on in **Settings → Job search**:

- **Bundesagentur für Arbeit**: the German federal job board, free, no
  key. Can leave out staffing agencies.
- **Arbeitnow** and **GermanTechJobs**: German job boards, free.
- **Adzuna**: a large aggregator; needs a free app id and key. Keep search
  terms to one or two words.
- **Company boards**: Greenhouse, Lever, Ashby and SmartRecruiters. Add the
  company's name from its board address.
- **MCP scraper**: any other site (StepStone, Indeed, XING …) through a
  scraping service such as Apify:
  1. Choose the provider and paste its token.
  2. Press **Test connection** and click the tool to use.
  3. Add targets (search terms or search page addresses).
  4. Switch it on and save.

  Use **Setup** on the card to add more scrapers, each with its own token
  and targets. Each job shows which board it came from.

Jobs that appear on several boards are kept once. Your filters run before
any AI call, so rejected jobs cost nothing.

If Ingest finds less than you expect, run **Doctor** (`jobpipe doctor`);
it checks every source and says what is missing. `jobpipe doctor --probe`
also shows how many jobs each Adzuna search finds.

Adzuna cuts descriptions at 500 characters. **Full Adzuna text**
(`jobpipe enrich`) fetches the full text in a browser window; Tailor does
this by itself for the jobs it tailors.

## Scoring and review

The AI reads your `profile.md` and each posting and gives a score from 0
to 100, one line on why, and flags such as "on-site 3 days a week".

- Write `profile.md` with specifics, and include an honest **Gaps**
  section: scores get much more accurate.
- State your real language level (for example "German B2"). The scorer
  judges the requirements a posting states, not the language it is
  written in.
- After editing `profile.md`, tick **rescore ones already scored** next to
  Score to score every job again. Statuses are kept.
- **Score** on one job scores that job again.

## Tailored resume and cover letter

**Tailor** writes, for each approved job, into
`applications/<company>-<title>/`:

```
resume.pdf   the resume to upload
cover.pdf    the cover letter (leave out with "no cover letter")
notes.md     matched keywords, gaps, checks, and the job description
```

- Your whole master resume is used: bullets are reordered and reworded
  toward the posting, and the summary is written for it. Skills keep your
  master's order.
- **Every change is checked** against your master: numbers, technologies,
  skills. Anything that can't be confirmed is listed at the top of
  `notes.md` for you to check. **Strict** stops the run if anything is
  flagged.
- **Language**: auto (the posting's language), English or German. For
  German, your master is translated once into `resume.de.json` and reused.
  You can also write `resume.de.json` yourself.
- **Edit resume**: change the title under your name, the summary, skills,
  every bullet and the projects; reorder, remove or add lines; switch the
  style. **Save** rebuilds the PDF without AI.
- **Add skills**: shows words from the posting your resume doesn't
  mention. Tick the ones you have (or type your own) and the resume is
  rebuilt with them.
- **Edit cover letter**: edit with a live preview, **Change with AI** with
  an instruction, or **Write from scratch**.
- **Tailor again** rewrites a job's documents from scratch.
  `jobpipe rerender` rebuilds finished documents after a template change
  without AI.
- **Personal website** on the Profile page is printed beside your email.
- Uploading a newer resume on the Profile page makes it the master for
  everything tailored afterwards; the old one is kept as `resume.json.bak`.

### Writing style

In **Settings → Writing style**:

- **Tone**: a preset, your own (**Custom**), or **None**.
- **Your instructions**: standing rules such as "short sentences, never say
  passionate", for the cover letter, the resume, or both.
- **Your stories**: real examples in your own words. The AI may use one
  per document where it fits.

## Applying with Apply

**Apply** on the dashboard (`jobpipe autoapply`) goes through your
tailored, approved jobs. For each one it opens the form in jobpipe's own
browser, fills every page, clicks Next, and at the last page sends the
form, or stops before sending, as your **Applying** settings say.

- **Filling**: your details, your saved answers, your resume, cover letter
  and documents. Open questions ("Why do you want to work here?") are
  answered by your AI from your resume and the posting. English and German
  labels both work (Vorname, Straße, PLZ, Lebenslauf, Anschreiben …).
  Forms inside a frame, as on SAP SuccessFactors sites, work too.
- **Drop-downs and radio buttons** ("Deutschkenntnisse",
  "Führerschein? Ja / Nein") are answered from your saved answers.
- **Salary and start date** are left for you on every form.
- **Needs you**: a job that needs something from you shows **Needs you**
  on its card, with the questions to answer right there. Tick **Use these
  answers on other forms too** to save them. Then press **Apply again**.
- **Signing in**: press **Open jobpipe's browser** (`jobpipe browser`) and
  sign in to a portal once; jobpipe's browser stays signed in. Choose
  Chromium, Chrome, Edge, Firefox or WebKit in Settings.
- **CAPTCHA or sign-in page**: with **Wait for me at a CAPTCHA or
  sign-in** on, you get a desktop notification. Solve it or sign in in the
  open window, and Apply carries on. After the wait time (default 10
  minutes) the job moves to Needs you.
- **Watching**: for the first applications (**Watch the first
  applications**), or always (**Watch every application**), the window is
  shown and you press **Send now** on the card yourself. Every page is
  screenshotted to the job's `.work/apply/` folder.
- **Limits**: **At most per day** (default 30) and a pause between
  applications.
- **Accounts**: create accounts on portals yourself; jobpipe never types
  passwords.
- **LinkedIn, Indeed and Glassdoor**: apply there yourself.

**Open & fill form** (`jobpipe apply <fingerprint>`) opens one job's form,
fills it, and leaves the browser to you. Press **Fill this page** after you
reach the real form (past a login or cookie banner), and **Done** to close
the browser.

## The browser extension (Chrome, Edge, Brave, Firefox)

The extension fills forms in your own browser, where you are already signed
in.

**Install**

- **Chrome, Edge, Brave**: go to `chrome://extensions`, turn on Developer
  mode, click **Load unpacked** and choose the folder shown on the
  dashboard's **Browser extension** card.
- **Firefox** (121 or newer): go to `about:debugging#/runtime/this-firefox`,
  click **Load Temporary Add-on** and choose `manifest.json` in that
  folder. Load it again after restarting Firefox.

Then open the extension's options, paste the token from the dashboard card,
and press **Test connection**.

**Use**

1. Keep the dashboard running.
2. Open an application form and click the extension's button.
3. Pick the job in the panel and press **Fill this page**.
4. Check the answers: answers the AI wrote are outlined in purple and
   listed as **AI**; questions for you (salary, start date …) are listed as
   **You**.
5. Press Next or Submit yourself, then **Fill this page** again on the next
   page.

It answers the same way Apply does, uploads your resume, cover letter and
documents, and works on forms inside frames. It only reads a tab after you
click its button, and only talks to your local dashboard.

The token is stored in `.jobpipe-token`. Keep it private.

## Your details and saved answers

`applicant.yaml` holds your details and an answer bank. Fill it from
**Settings → Your details**, or by saving answers on a job's **Needs you**
card. Answers are matched by words in the question:

```yaml
answers:
  "authorized to work": "Yes"
  "require sponsorship": "No"
  "Deutschkenntnisse": "C1"
```

Gender, ethnicity, veteran and disability questions are left blank unless
you set `fill_self_identification: true`.

If a form can't be filled, every tailored job has a ready folder: the
dashboard shows its full path with an **Open folder** button, so you can
upload the files by hand.

## Commands

Every command is also a button on the dashboard.

```bash
jobpipe dashboard --open       # the web page
jobpipe run                    # ingest, then score
jobpipe ingest                 # fetch new jobs
jobpipe score                  # score new jobs
jobpipe score --rescore        # score every job again
jobpipe score <fingerprint>    # score one job again
jobpipe review                 # open the review page
jobpipe tailor                 # resume and cover letter for approved jobs
jobpipe tailor --language de   # in German
jobpipe add -t "Title" --company "Acme" --url https://…   # add a job by hand
jobpipe enrich                 # full text for Adzuna jobs
jobpipe autoapply              # fill (and send) approved, tailored jobs
jobpipe apply                  # list approved jobs
jobpipe apply <fingerprint>    # open one form and fill it
jobpipe browser                # sign in to portals in jobpipe's browser
jobpipe rerender               # rebuild documents without AI
jobpipe untailor               # delete tailored documents
jobpipe stats                  # counts by status
jobpipe doctor                 # check config, sources and backend
jobpipe export                 # zip your setup for another machine
```

## Files

| File | What it is |
|---|---|
| `config.yaml` | Sources, filters, AI model, applying settings |
| `profile.md` | Your background, for scoring |
| `resume.json` | Your master resume ([JSON Resume](https://jsonresume.org/schema/)) |
| `resume.de.json` | German master |
| `applicant.yaml` | Your details and saved answers |
| `documents/` | Your Arbeitszeugnis, certificates … |
| `writing.json` | Writing style |
| `applications/` | Tailored documents, one folder per job |
| `jobs.db` | Every job and its status |
| `browser-profile/` | jobpipe's browser, with your sign-ins |

All of them are personal and gitignored.

## Moving to another machine

```bash
jobpipe export        # creates jobpipe-setup.zip
```

On the new machine:

```bash
git clone https://github.com/Dvaghani/Job-Apply-automation
cd Job-Apply-automation
unzip /path/to/jobpipe-setup.zip
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[browser]" && playwright install chromium
jobpipe doctor
```

Sign in to your AI (Claude Code, Antigravity, or set your API key) and load
the extension again with the new token.

## Tests

```bash
pip install -e ".[dev]"
pytest
```

The tests need no network. Browser tests use Playwright's Chromium; set
`JOBPIPE_CHROMIUM` to use another Chrome or Chromium.
