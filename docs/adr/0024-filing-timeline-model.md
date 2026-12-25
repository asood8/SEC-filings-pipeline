# ADR-0024: A learned model of companies' filing timelines

- **Status:** Accepted (2026-12-10)
- **Date:** 2026-12-10

## Context

Filingwire shows every filing from its watchlist the same way, and an alert can't tell a routine
filing from a surprising one. Most insider trades are planned sales, shares withheld for tax, or
awards; most 8-Ks are scheduled earnings releases. What makes a filing worth attention is how it
compares with what this company and its insiders usually file, and when.

SEC's own data describes that history: every company's list of filings (form, acceptance time,
and for 8-Ks the item numbers) and, since 2006, structured data sets of every Form 3, 4 and 5.
That is millions of events across thousands of companies, free, and needs no stock prices.

## Decision

Build a model of each company's **filing timeline** in six phases, each its own pull request
with tests:

| Phase | What |
|---|---|
| 0 | The dataset: `filings-timeline download`, `build`, `stats` (package `libs/timeline`) |
| 1 | Classical baselines (constant rates, an earnings-calendar model, a Hawkes process) and the evaluation harness |
| 2 | The neural model, trained on Kaggle |
| 3 | Production scoring: a `company_events` table written by discovery, numpy inference, scores saved by the parser |
| 4 | API, website and an "only unusual filings" alert filter |
| 5 | Nightly forecasts and company embeddings, Grafana, the runbook |

**The data (phase 0).** One event per filing a company makes about itself (10-K, 10-Q, proxy
statements, registrations, delisting...), one per 8-K item, and one per Form 3/4/5 whose issuer is
the company, with the Form 4's details: what kind of trade, the insider's role, its value, the
share of their holdings it moves, whether it was under a 10b5-1 plan, and whether it was filed
late. Times are SEC acceptance times. The sources are two of SEC's bulk files: the nightly
archive of every company's filing list, and the quarterly insider data sets: about 85 requests
in all, through the shared EDGAR client, instead of one request per company.

- **What is left out, and why:**
  - ownership schedules filed by other people about the company (13D, 13G): asset managers
    file thousands a year about the companies they hold, and a company's filing list doesn't
    say who filed them;
  - prospectus supplements and free-writing prospectuses (one bank filed 39,517 structured-note
    supplements), which would drown everything else;
  - SEC comment letters and the company's replies, which are published weeks after their date
    (a model would see them early);
  - Form 144 and annual reports to shareholders (ARS), electronic only in recent years, so
    their counts jump for reasons that have nothing to do with the companies;
  - amendments of registration statements, proxy statements and tender offer schedules (the
    first filing marks the event), employee plans' annual reports (11-K), conflict-minerals
    reports (SD), and forms of foreign issuers and investment managers (6-K, 13F).

  Merger and tender-offer filings (425, Schedule TO, 14D-9, 13E-3) are kept, whichever side of
  the deal the company is on: they are among the events most worth predicting.
- **Companies** are every issuer in the insider data sets since 2006 with at least four annual
  or quarterly reports since 2006, including companies that later stopped filing, so the model
  isn't trained only on survivors. Form 4s come from the insider data sets by issuer, not from
  the company's own filing list, which also holds the Form 4s it files as a holder of other
  companies' shares (4,072 in one company's list).
- **The dataset ends where the newest insider data set ends** (the end of its quarter), so its
  last weeks don't hold company filings without the insider filings beside them.
- **Splits by time, never at random:** train 2006–2021, validate 2022–2023, test 2024 onward.

**The model (phase 2)** is a small causal transformer over a company's last events (about
2–4 million parameters), predicting the time to the next event, its type given that time, and
its details: a neural temporal point process. It is trained with PyTorch, which lives in a
dependency group of its own (`ml`) and never in an image, on **Kaggle's free notebooks**
(training only; the data uploaded there is public SEC data, and no secret goes there).

**The gate.** Phase 3 starts only if, on the test years, the neural model gives the
non-routine events (everything but 10-K, 10-Q, earnings 8-Ks and proxy statements) a mean
negative log-likelihood at least 0.05 nats lower than the Hawkes baseline (about 5% more
probability on what actually happened), with calibration no worse. Otherwise the Hawkes model
ships instead. Phase 1 added a third condition: no worse than the best classical model on the
events that start a burst (see "Phase 1 result"), scored from an hour after the previous event
since phase 2 ("Phase 2: the third condition").

**In production** the services get **numpy** (one new dependency) and run the model with a
plain numpy forward pass, checked against PyTorch by a parity test. The weights (about 10 MB)
are published as a **GitHub Release asset**, with their SHA-256 pinned in the repository; the
image build downloads them and checks the hash. A filing whose scoring fails is saved without a
score: the model never stops the pipeline.

**Forecasts of adverse events are shown**, on the company page only, with careful wording:

- They describe filings, never conduct: "8-Ks reporting that past financial statements can no
  longer be relied on followed timelines like this one within 90 days in 2% of cases", never
  "X may restate its financials".
- Each number stands next to its base rate (all companies, and the company's industry) and the
  model's measured calibration for that event type; small numbers are shown as "under 1%".
- Only event types whose forecasts passed the calibration check on the test years are shown.
- Never in alerts, and no ranking of companies by an adverse forecast.
- The About page explains what the numbers are and aren't. They are not investment advice.

### Phase 0 result (2026-12-10)

- **7,647,065 events from 16,800 companies**, January 2006 to September 2026: train 6.03 million
  events (15,970 companies), validation 0.70 million (7,325), test 0.91 million (6,745). 11,235 of
  the companies stopped filing before 2026. Form 3/4/5 filings are 57% of the events.
- The downloads are 2.4 GB (85 requests). The build takes 7 minutes and 1.3 GB of memory from
  the zips, 2 minutes once each quarter's table is cached; the dataset is 55 MB.
- **Checks.** 8-Ks are accepted mostly between 4 and 6 pm Eastern (51%) and between 6 and 10 am
  (23%), never between midnight and 6 am: acceptance times are read in the right time zone.
  42% of sales before April 2023 say in a footnote that they were under a 10b5-1 plan (48% by
  the checkbox since); footnotes that mention a plan only to deny it are under 0.5% of mentions.
  15 insider filings have no entry in their issuer's filing list and are timed by their date.
- `filings-timeline stats` writes the full report (event types, gaps, Form 4 details) next to
  the dataset.

### Phase 1: the baselines and the evaluation (2026-12-10)

`filings-timeline baselines` fits three models and scores them; the neural model will be
scored by the same code (`filings_timeline.evaluate`).

- **Protocol.** Parameters are fitted on 2006-2021; settings (the rate model's prior strength
  and half-life) are chosen on 2022-2023; test (2024 on) is reported, never tuned on. A window
  is scored for the companies with an event in the year before it starts (chosen from the
  past only), each conditioned on its whole earlier history; a company that stops filing
  during the window is still scored, on its silence. A company's first event starts its
  history and isn't scored.
- **The measure.** Each model gives an intensity for every type at every moment. A window's
  log-likelihood per type is the log intensity at each of its events minus the intensity
  integrated over the window. The gate's number is minus their sum over the non-routine types,
  divided by the number of non-routine events: nats per non-routine event, with time in days.
  Events of one filing (an 8-K's items) share a timestamp; each is scored at the intensity
  left by the ones before it.
- **Calibration** uses the time-rescaling theorem: under the true model, the intensity of one
  type integrated between a company's consecutive events of that type is exponential with
  mean 1. The calibration error is the mean distance of those rescaled gaps' distribution
  (Kaplan-Meier, since the window's end cuts the last gap short) from the exponential, read
  at 19 points and averaged over the non-routine types by event count. **"No worse"** in the
  gate means at most 0.01 above the Hawkes model's.
- **The baselines**, each building on the one before:
  - *rate*: each type at the company's own recent rate (events weighted by a half-life),
    shrunk toward all companies' rate;
  - *calendar*: the rate times factors for the days since the company's last earnings release
    or periodic report, the days since its last event, its 10-Qs since the last 10-K (or
    deregistered), and the month; fitted by iterative proportional fitting;
  - *Hawkes*: a calendar as background, plus excitation between every pair of types on
    three timescales (an hour, two days, a month), fitted by expectation-maximization, which
    also refits the background's tables on the events the background explains. This is "the
    Hawkes baseline" of the gate: the strongest of the three by construction.
- **Form 3/4/5 details** are scored apart from the gate, against how often each value came
  with each type in the training years. Models see the 10b5-1 detail as plan or no plan: the
  checkbox added in April 2023 made "not under a plan" explicit, so before then it was
  almost never stated, and three values would mean different things in different years.

### Phase 1 result (2026-12-10, Hawkes background refitted 2026-12-11)

Fitted on all 15,970 training companies in 42 minutes (2.5 GB of memory); scoring the saved
models again takes under a minute (`filings-timeline baselines --rescore`). The rate model's
chosen settings: 90 days of the all-company rate as its prior, a one-year half-life.

| Model | NLL per non-routine event, validation / test | After a quiet hour, test | Calibration error, validation / test |
|---|---|---|---|
| rate | 5.366 / 5.285 | 7.143 | 0.167 / 0.171 |
| calendar | 4.123 / 4.004 | 6.909 | 0.153 / 0.156 |
| Hawkes | 1.822 / **1.717** | **6.822** | 0.117 / **0.123** |

Test: 6,731 companies, 756,747 non-routine events. Form 3/4/5 details from their training
frequencies: 3.047 nats per insider event on test.

- **Most of the Hawkes model's gain is inside bursts.** 55% of the non-routine test events come
  within an hour of the company's previous event: an 8-K's other items, directors' awards filed
  minutes apart, a merger's batch of S-8 amendments. There the Hawkes model scores -2.48 nats
  per event against the calendar model's 1.61.
- **As first fitted (PR #140) it was no better than the calendar model where a burst starts**:
  6.947 against 6.909 after a quiet hour on test. Its background was the fitted calendar times
  one factor per type, and the calendar's tables had been fitted to every event, bursts
  included: its "days since the last event" factor for the first day was dozens of times the
  later ones'. Excitation took the credit for the bursts, EM shrank the per-type factors, and
  the first event of a burst got less intensity than the calendar gives it.
- **The fix (2026-12-11):** the background's silence buckets under 30 days (the longest
  kernel) share one factor, leaving the weeks after an event to the excitation, and after EM
  converges each background table is refitted on the events' background shares, then EM runs
  again (twice). Left free, the short silence buckets and the kernels describe nearly the same
  thing: on a simulated process EM still found the true model, but only after about ten times
  as many passes. Test NLL 1.773 -> 1.717, after a quiet hour 6.947 -> 6.822, calibration
  0.125 -> 0.123; better on 14 of the 15 commonest types. Fitting takes 42 minutes instead of
  31.
- **So the gate gets a third condition** (added in phase 1; the decision above had two): on
  the test years the neural model's NLL after a quiet hour must also be at most the best
  classical model's there. Unusual-filing scores depend on how a burst starts; a model that
  only predicts bursts' later events better should not pass.
- **The bar** (the test years): NLL per non-routine event at most **1.6669**, calibration error
  at most **0.1325**, NLL after a quiet hour at most **6.8218** (the Hawkes model's). They were
  set before any neural model was scored. `models/baselines.md`, next to the dataset, has
  every number and the per-type tables. The third condition was changed before any neural
  model was scored on the test years: it is scored from one hour on, at most **6.1356**
  ("Phase 2: the third condition" below).
- Some types were more common in 2024-2026 than the Hawkes model expected from its training
  years (preliminary proxy statements 1.55 times, 8-K 3.01 delisting notices 1.39, 8-K 5.07
  shareholder votes 1.35); the calibration error is worst for the burstiest types (Form 4
  awards 0.25, S-8 POS 0.19).

### Phase 2: the neural model (2026-12-12)

`filings-timeline train` (module `filings_timeline.training`) fits the model and scores it on
the validation years; the test years are left for the gate. Its pieces:

- **Inputs** (`filings_timeline.features`, numpy, so production computes the same): each event
  as a few small integers, each with an embedding the model learns: its type and Form 3/4/5
  details; the time since the company's previous event (the same moment, under a minute, ...,
  two years); the hour, weekday and month in Eastern time; the calendar model's clocks after
  the event (days since the last earnings release or periodic report; 10-Qs since the 10-K,
  or deregistered); days since the last 10-K and the last proxy statement; and how many
  events, insider filings and 8-Ks the company filed in the year before.
- **The model** (`filings_timeline.neural`): a causal transformer reading at most 256 of a
  company's consecutive events (4 layers, width 128: 1.1 million parameters by default).
  Each attention head's weight on an earlier event fades with the time between the two, at a
  rate the head learns. A company's longer history is read in overlapping windows; each
  scores only events the window before didn't, so every event has at least 128 events of
  history behind it, or all the company's history.
- **Its output** after each event: every type's intensity, constant within each of 22 ranges
  of time since the event (the first hour, 1-3 hours, ..., one to two years, over two years),
  so the likelihood is exact, silence included. The first range is an hour, like the Hawkes
  model's fastest kernel: events that share a timestamp, such as an 8-K's items, can't score
  better through a finer range than the baselines have. A second head gives a Form 3/4/5's
  seven details given its type, compared with the training years' frequencies (3.05 nats
  per insider event). It starts as the all-company rate model: every type at its average rate.
- **Training** maximizes the same log-likelihood the baselines are scored on, over the
  training years (AdamW, a warm-up then a cosine schedule, gradients clipped at 1). After
  each epoch it scores the validation years and keeps the best epoch by NLL per non-routine
  event; it stops after 2 epochs without improvement.
- **Scoring** goes through `evaluate`, the code that scored the baselines:
  `filings_timeline.hazard.HazardModel` reads the model's intensities a batch of companies at
  a time. A test checks the two give the same numbers.
- **The weights** are saved as numpy arrays (`models/neural/weights.npz`) with the settings
  (`config.json`), so phase 3 can run the model without PyTorch.
- **PyTorch** is in the dependency group `ml` (`make sync` and CI install it), from PyTorch's
  CPU-only package index: 760 MB installed instead of several GB with CUDA. Images never get
  it: they install one package without development groups. Kaggle notebooks have their own,
  with CUDA. `make audit` checks it as the PyPI release it's built from.
- **On this laptop's CPU** one training step (32 windows of 256 events) takes about 0.75 s, so
  an epoch on every training company would take about 18 minutes; a GPU is for the real run.
- **A trial on the CPU** (2,000 training companies, the default model, 8 epochs, 22 minutes;
  validation on 1,000 companies, the Hawkes model scored on the same ones):

  | 2022-2023, 1,000 companies | Neural | Hawkes |
  |---|---|---|
  | NLL per non-routine event | **1.433** | 1.784 |
  | After a quiet hour | 7.075 | **6.957** |
  | In a burst | **-3.237** | -2.499 |
  | Calibration error | **0.108** | 0.121 |
  | Counts off | 0.134 | **0.074** |
  | Form 3/4/5 details | **2.008** (training frequencies: 3.010) | |

  Its whole gain is in bursts again: where a burst starts it is 0.12 nats worse than the Hawkes
  model, so it would fail the gate's third condition as first written. It was trained on an
  eighth of the companies and still improving (best epoch 7 of 8), so this says the code works,
  not what the full run will give.

### Phase 2: training on Kaggle (2026-12-13)

`filings-timeline package --owner <Kaggle username>` writes two folders to upload, under
`~/.cache/filings/timeline/kaggle/`:

- **`dataset/`**, a Kaggle dataset (55 MB, one flat folder, because Kaggle's uploader skips
  folders): the dataset's `events.npz` and `meta.json`, the Hawkes model and its scores
  (`hawkes.npz`, `evaluation.json`, for the comparison), the timeline package as a wheel, and
  `manifest.json`: each file's SHA-256, the commit, and whether the package had changes not
  yet committed.
- **`notebook/`**: `libs/timeline/kaggle/train.py` as a notebook, with its
  `kernel-metadata.json`: private, GPU T4 x2, internet off.

The notebook runs in this order:

1. It finds the dataset and checks every file against the manifest.
2. It checks the machine. Kaggle's image has Python 3.13, numpy 2.4.6 and PyTorch 2.14.1
   built for CUDA 13 (on 2026-12-17 it had numpy 2.1.3 and PyTorch 2.11.0: see "Phase 2
   result: training on Kaggle"). That build has no code for the P100, hence the T4.
3. It installs the wheel without its dependencies. Training imports only numpy and PyTorch:
   `download` and `build` are the only commands that need the SEC client.
4. It runs `filings-timeline train` once for each entry of `RUNS`, in its first code cell (a
   list of option lists; one run with the defaults unless changed). Each run goes to
   `/kaggle/working/runs/run-N`, and the one with the lowest NLL per non-routine event on the
   validation years is copied to `/kaggle/working/neural`. Runs are compared only on the same
   validation companies: every run must have the same `--validation-sample`, checked before
   any training. The validation sample is drawn apart from the training one, so `--sample`
   doesn't change it, and `training.json` holds the companies' SHA-256 as a last check.
5. It starts no further run if the longest so far (plus the gate's scoring) might not finish
   within `HOURS` (8) of the start: Kaggle stops a session at its time limit, and the output
   is lost with it.
6. With `GATE` on (off by default), it runs `filings-timeline gate` on the kept model alone.
7. It writes `run.json` to `/kaggle/working/neural` beside the weights and scores: every run's
   options and validation scores, which was kept, the gate's verdict, versions, the GPU,
   minutes, and each output's SHA-256.

How it was checked:

- **Tests** run the notebook's source on a simulated dataset.
- **A rehearsal** ran the generated notebook in a Python 3.13 / numpy 2.4.6 / PyTorch 2.14.1
  environment on the real dataset, with a tiny run: the wheel installed alone and the run took
  25 seconds.
- **Not tested:** the GPU itself, or how long an epoch takes on one.

**Once, by hand:**

1. A Kaggle account, with its phone number verified (Kaggle requires that for GPUs).
2. An API token (kaggle.com/settings, API, Create New Token), saved as the only line of
   `~/.kaggle/access_token` with mode 600 (the older `kaggle.json` works too). It's a secret
   and never goes in the repository.

**Each run:** the [Kaggle CLI](https://github.com/Kaggle/kaggle-cli) is run by hand through
`uvx`, not added as a dependency. Its 2.2.5 release imports `six` without declaring it, hence
`--with six`.

1. `uvx --with six kaggle datasets create -p <dataset>` (`datasets version` after the first
   time).
2. `uvx --with six kaggle kernels push -p <notebook>` starts the run on Kaggle's machines;
   nothing runs on the laptop.
3. `uvx --with six kaggle kernels status` follows it.
4. `uvx --with six kaggle kernels output <owner>/filingwire-timeline-training -p <folder>`
   fetches the results.

The same can be done by hand on Kaggle's website. Kaggle limits GPU hours per week and the
length of one run, and shows both in its settings.

### Phase 2: the gate command (2026-12-16)

`filings-timeline gate` judges one model on the test years, so they are never used to choose
between models:

- **What it needs:** a model `train` made and scored on validation (`training.json` beside
  the weights) and the classical models' test scores (`models/evaluation.json`). It refuses
  a model trained on a dataset with other filing types, and scores whose bar for a counted
  condition is missing (saved before its measure existed: `baselines --rescore` adds it).
- **What it scores:** the model on every company active on the test years, by the walk that
  scored the baselines. The bar comes from the same code as `baselines.md`'s gate section
  (`report.gate_conditions`), so the two can't disagree.
- **What it writes:** `gate.md` and `gate.json` beside the model: every condition, its bar,
  and passed or failed. The third condition is scored in the form `report.THIRD_CONDITION`
  names ("from one hour on" since 2026-12-17; the whole stretch is shown, not counted).
- **One model:** every run is appended to `models/gate-log.jsonl` (the model's SHA-256, the
  time, the verdict). The gate refuses:
  - weights already in the log, wherever they are copied;
  - a folder with a `gate.json` (and `train` refuses to train into one, so a verdict never
    sits beside other weights);
  - any further model, unless `--again REASON` gives the reason for a second look. The log
    and `gate.md` record it ("model 2 scored there").

  The package carries the local log to Kaggle. With `GATE` on, the notebook checks it, and
  the bar, before any training. Its log is saved with the output, to be added to the local one
  when the results are fetched.
- **Exit status:** 0 passed, 1 failed (a result, not an error), 2 not scored.

### Phase 2: the third condition (proposed 2026-12-16, decided 2026-12-17)

The CPU trial failed only the third condition. Splitting its score shows that the condition
is at fault, not the model. On the validation years, for the trial's 1,000 companies:

| After a quiet hour | Neural (trial) | Hawkes | Calendar |
|---|---|---|---|
| The whole stretch (the third condition) | 7.075 | **6.957** | 7.086 |
| = the first hour's expected events | 1.158 | 0.688 | 0.055 |
| + scored from one hour on | **5.917** | 6.269 | 7.031 |

- **Why the condition misfires:**
  - A stretch counts as "after a quiet hour" because of its outcome: no event came within
    the hour.
  - Its score still includes the events the model expected in that first hour.
  - A model that predicts bursts well puts probability there: an 8-K's other items,
    directors' awards minutes apart. It is then charged for it on exactly the stretches
    where no burst followed.

  So a model that predicts bursts better can fail the condition even while it forecasts
  the start of a burst better. Scored from one hour on, the trial beats Hawkes by 0.35 nats.
- **What it was meant to check** is when the next event comes, given that none came within
  the hour. Scoring from one hour on measures exactly that: the first hour's survival is left
  out, and the rest of the stretch and the event are kept. Whether a follow-up comes within
  the hour is still judged by the first condition, with everything else.
- **It changes phase 1's reading too.** Hawkes's gain looked to be "all inside bursts"
  because it lost to the calendar model after a quiet hour (6.947 against 6.909 then). That
  was the same effect. Scored from one hour on, Hawkes is far ahead (test years: 6.136
  against 6.854).
- **The classical models on the test years** (the neural model has not been scored there):

  | After a quiet hour | Rate | Calendar | Hawkes |
  |---|---|---|---|
  | The whole stretch | 7.1434 | 6.9090 | **6.8218** |
  | Scored from one hour on | 7.1346 | 6.8537 | **6.1356** |

**The decision (2026-12-17):** the third condition is "NLL after a quiet hour, scored from one
hour on, at most **6.1356**", the Hawkes model's, the best classical model either way. The
owner chose it before any neural model was scored on the test years, on the trial's
validation scores; the bar, like the other two, is a classical model's test score. The other
choices were keeping the condition as written (the neural model would likely fail it on burst
prediction alone, and Hawkes would ship) and dropping it (nothing would then stop a model that
is better only inside bursts). Every report shows both numbers, and only the one from one hour
on counts: the walk measures each stretch's first hour when the scoring asks (`head_days`), and
`Result.nll_after_quiet_from_hour` holds the result. `filings-timeline baselines --rescore`
adds it to saved scores (65 seconds; no number before changed).

### Phase 2 result: training on Kaggle (2026-12-17)

**Getting it to run.**

- **A new account can't run background notebooks:** Kaggle refused `kernels push`, and "Save
  Version" on the website, with "Your account is too new to run notebooks". The editor's own
  sessions worked. The block lifted within about an hour.
- **The website's "Import Notebook" mixed up the cell types:** a text cell ran as Python. Pasting
  `train.py` as one code cell works, since its text cells are comments. `kernels push` sends
  the notebook unchanged.
- **The token** is now an access token in `~/.kaggle/access_token`. Kaggle CLI 2.2.5 needs
  `uvx --with six`.
- **Kaggle's image** has Python 3.13.16, PyTorch 2.11.0+cu130 and numpy 2.1.3, not the
  versions above. Its numpy saved `np.savez`'s `allow_pickle=False` as one more array, which
  `neural.load` refused, and the gate loads the model from disk. Fixed before any gate. All
  timeline tests pass under these versions, and the notebook with the gate on a simulated
  dataset too; before the fix, 8 failed there.
- **Datasets mount** at `/kaggle/input/datasets/<owner>/<slug>/`. The notebook searches
  `/kaggle/input`, so it finds them.

**Speed.** On one T4, a step (32 windows of 256 events) takes about 0.05 s, about 15 times
the laptop's CPU. A full epoch over all 15,970 training companies (46,053 windows, 1,440
steps), with the validation years scored after it, takes 84 s. The default run (8 epochs,
early stopping) took 11 minutes.

**The first run** (the default settings):

| 2022-2023, 7,258 companies, 590,807 non-routine events | Neural | Hawkes |
|---|---|---|
| NLL per non-routine event | **0.9966** | 1.8223 |
| After a quiet hour, from one hour on | **5.5306** | 6.2234 |
| After a quiet hour, the whole stretch | **6.4613** | 6.8970 |
| In a burst | **-3.6276** | -2.4719 |
| Calibration error | **0.0823** | 0.1167 |
| Counts off | 0.0927 | **0.0711** |
| Form 3/4/5 details (training frequencies: 3.0527) | **1.8215** | |

- **Best epoch 5 of 7:** validation got much worse on epochs 6 and 7 (1.2872, 1.7338) while
  the learning rate fell, so early stopping kept epoch 5.

**The tuning runs** (one session, 48 minutes; the same validation companies, by SHA-256):

| Settings | Minutes | NLL non-routine | From one hour on | Calibration | Validation by epoch |
|---|---|---|---|---|---|
| The defaults (the first run) | 11 | **0.9966** | 5.5306 | 0.0823 | 1.336 1.179 1.090 1.044 **0.997** 1.287 1.734 |
| Learning rate 5e-4 | 12 | 1.0629 | 5.5907 | 0.0862 | ... 1.071 **1.063** 1.094 1.347 |
| Learning rate 3e-4 | 12 | 1.1357 | 5.6597 | 0.0898 | ... 1.176 1.152 1.142 **1.136** |
| 5e-4, 12 epochs, patience 3 | 13 | 1.0552 | 5.5769 | 0.0847 | ... 1.068 **1.055** 1.421 3.991 9.118 |
| The defaults, seed 1 | 11 | 1.0609 | **5.5364** | **0.0788** | 1.338 1.162 1.127 1.358 **1.061** 1.360 3.054 |

- **Noise:** the defaults gave 0.9966 and 1.0609 with two seeds, so differences under about
  0.06 say little.
- **Only validation's timing blows up.** In every run the training NLL stays flat or falls,
  and so does the details' validation NLL; the validation NLL of the times climbs to 8 and
  more. That is not the optimizer diverging.
- **The cause: same-moment follow-ups are rewarded at no cost.** The first hazard range is
  [0, 1 h). A follow-up at the same moment ends a stretch of no length, so its log intensity
  counts with nothing expected against it. Where training always shows one (an 8-K's 9.01
  after its 1.01), the rate climbs to the cap (log 15 a day, 3.3 million a day), and the rare
  case without one pays the whole hour: up to 136,000 nats for one stretch. The kept first
  model already touches the cap (log 15.00; 1,868 positions at 10 or more). Its costliest
  validation stretch is 2,233 nats, 2,227 of them the first hour's expected events. 99.99% of
  stretches cost under 91, and the worst 10 are 1.1% of the total. Later epochs saturate
  more contexts until validation collapses.
- **What it means for the gate:** a runaway stretch on the test years can only hurt the first
  condition. The third leaves out each quiet stretch's first hour, and a few gaps don't move
  the calibration error. On 400 validation companies, the gain splits into 23% after a quiet
  hour, 29% at the same moment as the previous event, and 48% the rest of the burst; without
  the same-moment events the neural model would still be 0.57 nats better.
- **The fix:** a lower cap (`--max-log-rate`, 15 by default so saved models score as
  before). With log 8 (about 3,000 a day), a same-moment follow-up can still be given 99%, and
  a case without one costs at most 124 nats per type.

**The cap runs** (one session, 52 minutes, from commit f841b29):

| Settings | Minutes | NLL non-routine | From one hour on | Calibration | Validation by epoch |
|---|---|---|---|---|---|
| Cap log 8 | 12 | 0.9498 | 5.4961 | **0.0725** | ... 0.994 0.965 0.957 **0.950** |
| Cap log 10 | 12 | 0.9715 | 5.5127 | 0.0810 | ... 0.998 **0.972** 0.985 0.997 |
| Cap log 8, 12 epochs, patience 3 | 17 | **0.9176** | **5.4721** | 0.0786 | ... 0.939 0.927 **0.918** 0.929 0.932 |
| Cap log 8, seed 1 | 12 | 0.9447 | 5.5002 | 0.0778 | ... 0.961 0.954 **0.945** |

- **The collapse is gone.** With the cap at log 8, validation falls every epoch until mild
  overfitting at 11 and 12, and two seeds differ by 0.005. At log 10 it turns up after
  epoch 6.
- **The kept model** (cap log 8, 12 epochs, best epoch 10, 1,097,706 parameters):
  - its highest log rate is 8.00;
  - its costliest validation stretch is 555 nats (2,233 before), and the worst 10 are 0.67% of
    the total.
  - On the 400 validation companies: after a quiet hour 6.4775 (Hawkes 6.9344), at the same
    moment -3.3869 (-1.0215), the rest of the burst -3.7527 (-2.7476).
- **The candidate for the gate** is that model, the best of the nine runs on the validation
  years (0.9176 against Hawkes's 1.8223). It was chosen on validation alone. Its
  `model_sha256` is `105f5dc3a7006d2bc78b09f860a838658e768ebf7ee811274c9083157c68a868`.
- **No looking ahead:** the state at an event predicts only the gap to the next one and its
  type, and every input is of the event itself or earlier ones (features.py). Checked by reading
  the code and by `test_a_position_never_sees_later_events`.

### Phase 2: events at the same moment (2026-12-17)

A filing's items share its acceptance time: an 8-K's items, a Form 4's several reporting
owners. The dataset stores events at the same moment in the order of their type (98.1% of such
pairs go up in type, none down), so a model that reads the previous event's type can learn that
a follow-up at the same moment is never of an earlier type. That is an artifact of sorting, not
a forecast: in production a filing's items arrive together. The Hawkes model can't use it.

- **How much it could matter:** 9.5% of the validation years' non-routine events (55,453) come
  at the same moment as the company's previous event. The scores after a quiet hour, the third
  condition's included, don't involve them.
- **What changed:** the reports show those events apart, with the rest of the burst
  (`Result.nll_same_time`, `events_same_time`, `nll_rest_of_burst()`). Reported only: the gate
  and its bar are unchanged, and `baselines --rescore` changed no earlier number. Hawkes:
  -1.0272 nats per event at the same moment on validation, -1.0764 on test.
- **For production** (phase 3): score a filing's items together, so the order they're stored in
  can't matter.

### Phase 2 result: the gate (2026-12-17)

**Passed**, once, on the model chosen on the validation years (cap log 8, 12 epochs, best
epoch 10; `model_sha256` `105f5dc3a7006d2bc78b09f860a838658e768ebf7ee811274c9083157c68a868`).
The test years were 6,731 companies and 756,747 non-routine events from 2024 to 2026-10-01.
`models/gate-log.jsonl` holds this one entry.

| Test years | Neural | Hawkes | Bar | Result |
|---|---|---|---|---|
| NLL per non-routine event | **0.7657** | 1.7169 | 1.6669 | passed |
| Calibration error | **0.0866** | 0.1225 | 0.1325 | passed |
| NLL after a quiet hour, from one hour on | **5.3820** | 6.1356 | 6.1356 | passed |
| NLL after a quiet hour, the whole stretch (shown, not counted) | **6.3580** | 6.8218 | 6.8218 | - |
| In a burst | **-3.8371** | -2.4847 | | |
| at the same moment as the previous event (77,655 events) | **-3.5242** | -1.0764 | | |
| the rest of the burst (337,442 events) | **-3.9091** | -2.8088 | | |
| Counts off | 0.0845 | **0.0725** | | |
| Form 3/4/5 details, nats per insider event | **1.7775** | | | |

The details are scored against the training years' frequencies (3.0467), not against Hawkes.

- **Where it ran:** on the laptop's CPU, from the weights downloaded from Kaggle: scoring only,
  2.5 minutes. The notebook's `GATE` would have trained new weights first, and they would
  differ from the ones chosen.
- **Where the gain is:** 0.95 nats per non-routine event in all. The burst away from the same
  moment gives 52% of it, after a quiet hour 22%, and the same moment 26%. Without the
  same-moment events, the model still beats Hawkes by 0.78 nats (1.2562 against 2.0363), well
  past the 0.05 margin. So the sorting artifact ("Phase 2: events at the same moment") doesn't
  carry the result.
- **Where it is worse:** the counts are off by more than Hawkes's (0.0845 against 0.0725), as
  on validation. The gate doesn't count this, but a forecast shown on a company page would need
  it to be better.
- **What's next (phase 3):**
  - the forward pass in numpy, so production doesn't need PyTorch;
  - a filing's items scored together;
  - the weights as a GitHub Release asset with the SHA-256 pinned (4.4 MB).

  Any later model needs `--again` and its reason before it is scored on the test years.

### Phase 3: the forward pass in numpy (2026-12-17)

`filings_timeline.inference` runs the trained model without PyTorch:

- **What moved there from `neural`:** the settings (`Config`), the windows (`make_chunks`) and
  the name of older numpy's stray array (`STRAY`). `neural` imports them, so the settings and
  windows are the same code in training and production.
- **`NumpyModel`** reads `config.json` and `weights.npz` and checks every weight's name and
  shape against the settings. Its `hidden`, `log_hazard` and `mark_logits` match PyTorch's,
  for one window of a company's events at a time.
- **`inference.hazards`** gives the evaluation's `HazardModel` the intensities from the same
  windows `neural.hazards` reads.
- **The arithmetic** is PyTorch's in float64. GELU's error function is Abramowitz and Stegun's
  7.1.26, off by under 1.5e-7, since numpy has none.

How it was checked:

- **Tests:**
  - A model with every weight random gives the same states, intensities and details as
    PyTorch, within 1e-4. It scores the same through the evaluation, within 1e-5.
  - Its weights have PyTorch's names and shapes.
  - It runs in a process where PyTorch can't be imported.
  - Four deliberate mistakes each fail the tests: no fading, another layer-norm epsilon,
    PyTorch's tanh approximation of GELU, and attention that sees later events.
- **The gated model on 400 validation companies** (36,198 events, scoring only):
  - The log intensities differ from PyTorch's by 6e-6 on average and 2e-3 at most (float32).
  - NLL per non-routine event (1.020102), calibration and the score from one hour on agree to
    six decimals.
- **Speed:** 19 seconds for those companies on the laptop, against PyTorch's 2.4 s on 4 threads.
  A full window of 256 events takes about 0.2 s, enough to score a filing when it arrives.

Next in phase 3:

- events written by discovery, and scores saved by the parser;
- the weights as a GitHub Release asset, with the SHA-256 pinned (with the owner's OK);
- a filing's items scored together.

### Phase 3: events in production (2026-12-17)

A table, `company_events`, holds each watchlist company's timeline, the model's input: one row
per event (company, accession number, token, time, the seven details). Three things write it,
all by the dataset's rules (`filings_timeline.events` and `store`):

- **Discovery**, on every poll: the filings in the company's list from its lookback on, one event
  per 8-K item, paper filings at 21:00 UTC on their filing date. Rows already there stay.
- **The parser**, for each Form 4 and 4/A: its event in the issuer's timeline, with the details
  the dataset computes from SEC's insider data sets. A reparse replaces it.
- **The seed** (`filings-timeline seed`), once: the history, from the laptop's downloads.

Where production can't see what the dataset sees:

- **Forms 3 and 5** are never fetched, so they come from the filing list without details. On 400
  validation companies, scoring with those details left out cost 0.07 nats per non-routine event
  (NLL 1.0201 -> 1.0905). Fetching them would be one SEC request more per filing: later, if the
  scores need it.
- **SEC's late flag** is now parsed (`timeliness`), but Form 4s parsed before read as unflagged.
  The flag is set on 0.09% of 2026's Form 4s; the date rule decides the rest. So the parser's
  version stays 1, and `filings-rebuild-key-fields` fills their events without a reparse.
- **Figures** are rounded half up to two places, as the insider data sets have them: 23,660.235
  shares at $42.265 are $999,999.83 in the document but $1,000,113 in the data set, which is
  another size bucket.

How it was checked:

- The 31 Form 4 fixtures that are in the 2025-2026 insider data sets give the dataset's token
  and details. Their rows are saved as a fixture and read by the dataset's own reader. Leaving
  out the rounding or the late flag fails the test.
- The filing lists of all 500 watchlist companies in the submissions archive give exactly the
  builder's 265,075 events.
- Discovery and the parser don't import numpy: the timeline package's events, details and
  vocabulary are plain Python. So the parser's memory is unchanged; their images only gain
  numpy's files.

The seed:

- Until the dataset's end (2026-10-01) it writes the companies' events in the dataset, Forms 3 to
  5 with their details. After that, their filing lists in the archive (downloaded 2026-12-10). A
  filing the parser already recorded keeps its row, and running it again adds nothing.
- It writes the whole history, not only the last 256 events, because the inputs reach further
  back: days since the last 10-K and proxy statement, the earnings clocks, the events of the
  year before.
- On the dev database (99 companies): 239,040 rows in 88 s, 52 MB with indexes, 2.7 MB in a
  `pg_dump`. For production's 500: about 960,000 rows and 210 MB, and the nightly backup grows
  from about 1.2 MB to about 12 MB (R2 keeps 30 days: about 0.4 GB of the free 10 GB).
- **The gap:** Forms 4 and 4/A filed between 2026-10-01 and each company's first discovery
  backfill (2026-10-15 to 10-30) are missing until the 2026q4 insider data set comes out (January
  2027) and the seed runs again. ExxonMobil's new holding company (CIK 2115436) is too new for the
  dataset, so its timeline starts with its filing list.

The weights are published as the GitHub Release `timeline-model-1` (`config.json`,
`weights.npz`, the training record and the gate's result).

Next in phase 3: the parser scores each new filing, with the weights from that release checked
by SHA-256. A failure to score never holds up a filing.

### Phase 3: scores (2026-12-17)

The parser scores each filing as it parses it (`filings_timeline.score`, `filings_parser.scoring`)
and saves the score in `timeline_scores`, in the parse's transaction, before `filings.parsed`
goes out. Whatever reads the filing next (an alert filter, in phase 4) can read its score too.

- **The surprise** is minus the log of the intensity the filing's type had when it arrived,
  given the company's last 256 events: the quantity the gate scored. An 8-K is one event per
  item. Its score is its most surprising item's, the later items read with the first one known.
- **The percentile** is the share of the company's earlier events in the same window that were
  less surprising. Only events read with the context training gave them count (from the
  company's first event, or with at least half a window before them), so a full window compares
  with 127. Under 20 gives no percentile.
- **The reason** says it in words: "An 8-K, item 3.02 (Unregistered Sales of Equity Securities):
  at that moment the model expected about one every 10 years, more unusual than 99% of the
  company's 127 filings before." Each 8-K item counts as one of those filings. Rates rarer than
  once a century read "less than one a century": the data covers 20 years, so a longer figure
  is the model extrapolating (production's first scores included "one every 54,437,609 years").
  The share is rounded down, and "any of" means every earlier filing really was less unusual
  (2026-12-17).
- **A Form 4's details** (who traded, how much) get their own surprise, given its type. It is
  saved, not yet used.
- **Never in the way:** the score is written in a savepoint. A failure is logged, counted
  (`filings.timeline.scores`, outcome `failed`), undone, and the filing goes on without one.
  So is a filing with no earlier event to read it after (`unscored`).
- **The model** is the gated one, in the parser image from the Release `timeline-model-1`,
  pinned by SHA-256 (`docker/service.Dockerfile`). Each score records the model's hash (the
  gate's, `105f5dc3...a868`).
- **Earlier filings:** `filings-timeline-score [--days N]` scores parsed filings that have no
  score (no SEC calls, no events out).

Checked:

- **Tests:**
  - A filing's surprise is minus the log intensity the evaluation reads for it, to 1e-9.
  - Later events don't change it.
  - The window and the comparison follow training's context rule.
  - A failed score is undone, and the filing is still parsed and announced.
  - The image's pins name the release, where the parser's settings look.
- **The dev database** (99 companies, seeded, the parser's Form 4 events filled from MongoDB):
  - 817 filings scored, 17 without events, none failed.
  - Mean percentile 0.45 for Form 4s and 0.76 for 8-Ks. The comparison is with all of the
    company's recent events, mostly Form 4s, so an 8-K tends to rank higher.
  - At or above the 95th percentile: 1.7% of Form 4s and 8.8% of 8-Ks.
  - The highest were an unregistered stock sale (item 3.02), material agreements (1.01), rare
    Form 4 kinds and Form 4/As. The lowest were earnings 8-Ks filed with the 10-Q.
- **Cost:**
  - About 0.09 s a filing on the laptop with one BLAS thread. With numpy's default of a thread
    per core it was slower (117 s against 77 s for 834 filings) and used 25 times the CPU, so
    the parser runs with `OPENBLAS_NUM_THREADS=1`.
  - The parser's memory goes from about 85 MiB to about 150 MiB (scoring JPMorgan's filings,
    3,845 events), so its request goes from 128 to 160 MiB; the limit stays 256 MiB.

### Phase 3 in production (2026-12-17)

- **The seed** wrote 962,169 rows for the 500 watchlist companies in 7 minutes from the laptop
  (959,773 from the dataset, 2,931 from the filing lists after 2026-10-01). Two companies
  aren't in the dataset at all; ExxonMobil's new holding company is one. The table is 241 MB,
  above the 210 MB estimate. The parser's Form 4 events were then filled in from MongoDB
  (4,066 Form 4s, 18 Form 4/As).
- **Scores:** the last 90 days, scored again once the history was in: 5,153 scored, 24 with
  no earlier event, none failed. 8-Ks average the 77th percentile (13% at or above the 95th),
  Form 4s the 49th (2.8%): the same pattern as on the dev database, so any threshold has to be
  per form.
- **An incident:** the first parser image with the model crash-looped for 80 minutes. `ADD
  --chmod=0644` had made the model's directory 0644, which the app's user can't enter (#163).
  Nothing was lost; filings waited in Kafka. Each built image now runs once as its own user
  before it is published (ADR-0019).
- **Memory:** the parser holds about 134 MiB of its own memory plus about 24 MiB of file
  cache, within the 160 MiB request. A second process holding the model in its container would
  pass the 256 MiB limit, so earlier filings are scored from the laptop (runbook).
- **Companies off the watchlist:** the timeline table covers 523 companies, not 500. The
  parser records a Form 4 under its issuer, as the dataset does, so a Form 4 that a watchlist
  company files as an insider of another company adds an event to that company's timeline
  (Bank of America in municipal funds, Berkshire Hathaway in Lennar or DaVita, Prudential in
  its PGIM funds). Those events are right, and kept. But the seed covered only the watchlist,
  so those timelines hold little more than these filings, and their scores have no percentile
  (on the dev database: 7 such scores, none with one). **Phase 4 ranks filings by percentile,
  never by surprise alone**: a surprise measured against a nearly empty history means nothing.

### Phase 4: unusual filings (2026-12-18)

Decided with the user on 2026-12-18. Three pull requests, each deployed before the next: the
API, the website, then alerts.

- **What "unusual" means:** the model found the filing's type and timing rarer than almost all
  of the company's recent filings. It says nothing about whether the news is good or bad, and it
  isn't investment advice. The website's About page says so.
- **A threshold for each form** (`filings_common.unusual`): 8-Ks are unusual from the 99th
  percentile, Form 4s from the 95th, and amendments count as their form. One threshold for both
  would flag 13% of 8-Ks and 3% of Form 4s (production's first 90 days of scores, at the 95th),
  because the comparison is with all of the company's recent filings, mostly Form 4s. The
  estimate at these thresholds: about two unusual filings a day across the 499 companies, one or
  two a year for a typical company (the 8-K share extrapolated from the dev database). They are
  checked against production's scores once the API shows them, before alerts use them.
- **No percentile, nothing shown:** a filing compared with fewer than 20 earlier filings has no
  score in the API, and is never unusual ("Phase 3 in production").
- **Worded when read:** the wording moved from `filings_timeline.score` to
  `filings_common.unusual`, plain Python, and the API words each score from its numbers when it's
  read. The reasons saved before the wording changed (#167) read the new way without a
  rescoring, and so will any later change of wording. The parser still saves its own text.
- **The API:** every filing carries `timeline_score` (`unusual`, `percentile`, `compared_with`,
  `event`, `expected_per_year`, `reason`), in every list and on its page. `GET /filings` and the
  Atom feed take `unusual=true`; an unusual filing's feed entry says why.
- **The website:** an "Unusual" badge on filings in every list (the feed, search, company and
  filing pages), an "Only unusual filings" choice on the feed (its Atom link follows), a "How
  unusual" section on the filing page with the reason, for every filing with a score, and an
  About page section on what the mark is and isn't. The About page states the thresholds in
  words; a test checks them against `filings_common.unusual`.
- **Alerts** (ADR-0012, "Unusual filings only"): any alert can be limited to unusual filings,
  and one with no company and no query follows every unusual filing on the watchlist. Every
  alert about an unusual filing says why. These describe past filings, so the rule that adverse
  forecasts never appear in alerts doesn't apply to them.

### Phase 5: forecasts (2026-12-19)

**How a forecast is made** (`filings_timeline.forecast`). For a company and a day, the model
plays out 32 possible next 90 days from the company's events so far: when the next event comes
(from the model's intensities over its hazard ranges), which type, and a Form 3/4/5's details,
then reads that event back and draws the next, until the 90 days are up. Each drawn event is read
by the stored keys and values of the ones before it (`NumpyModel.remember`/`extend`), so a
future costs one forward pass an event. The 21 rare types forecast (late-filing notices,
amended reports, 8-K items 1.02, 1.03, 2.04, 2.05, 2.06, 3.01, 4.01, 4.02, 5.01, contested
proxies, deregistrations, delistings) are never drawn: their intensity is summed along each
future, and the chance of at least one is one minus the mean of exp(-sum), with much less noise
than counting the rare draws. Two details follow SEC's data: an 8-K item drawn less than a minute
after another comes at the same moment, as an 8-K's items do, and a future stops at 512 events
(202 of the 1.8 million futures below did, one in 9,000).

**Calibration and baselines** (`filings_timeline.forecast_check`, `filings-timeline
forecast-check`). Forecasts are made at the start of each quarter for every company with events
before it, and judged by whether a filing of the type came in the 90 days after. On the
validation years (2022-2023: 56,640 forecasts, about 1.5 hours on 8 laptop cores, no training) each
type gets one shift of its log-odds, fitted by logistic regression and pulled toward none; the
model's own forecasts were off in level for many types (2023's observed over expected: NT 10-Q
1.5, 8-K 3.01 1.9, 15-12G 2.5, DFAN14A 0.4), as were base rates from 2017-2021, so the period
shifted (the SPACs' wind-downs) rather than the model failing. Three plain forecasts to beat: the
share of all companies' 90-day stretches with one (5 years before), the share in the company's
SIC major group (pulled toward all, weight 50 stretches), and the company's own last 12
quarters (pulled toward its group's share, weight 4).

**The check** (the same practice as the gate: written down before the test years were
seen, run once, logged in `models/forecast-log.jsonl`; another calibration or model needs
`--again REASON`). A type's forecasts are shown only if, on the test years (2024 on), it had at
least 20 filings, the forecasts' log loss is below the industry share's, observed over expected
is within 2/3 to 3/2 or no further off than the industry share's, and the area under the ROC curve
is at least 0.7 (likelier companies rank above less likely ones). The check judges the
calibration fitted on both validation years; on the validation years themselves, fitted on 2022
and judged on 2023, 15 of 21 types pass:

| Type | Had one | Expected | Observed / expected (industry's) | Skill over industry | AUC (own past's) | Passes |
|---|---:|---:|---:|---:|---:|---|
| NT 10-K | 316 | 325.7 | 0.97 (0.61) | 55.7% | 0.978 (0.766) | yes |
| NT 10-Q | 1621 | 1068.3 | 1.52 (1.50) | 36.3% | 0.921 (0.837) | no: expected close to observed |
| 10-K/A | 592 | 539.8 | 1.10 (0.96) | 17.6% | 0.840 (0.660) | yes |
| 10-Q/A | 228 | 354.5 | 0.64 (0.70) | 6.3% | 0.736 (0.596) | no: expected close to observed |
| 8-K 1.02 | 695 | 690.8 | 1.01 (0.98) | 8.8% | 0.741 (0.610) | yes |
| 8-K 1.03 | 90 | 44.9 | 2.01 (1.60) | 29.8% | 0.932 (0.703) | no: expected close to observed |
| 8-K 2.04 | 122 | 95.4 | 1.28 (1.38) | 15.9% | 0.848 (0.667) | yes |
| 8-K 2.05 | 273 | 229.8 | 1.19 (1.82) | 9.5% | 0.788 (0.771) | yes |
| 8-K 2.06 | 50 | 33.0 | 1.51 (0.91) | 4.4% | 0.736 (0.596) | no: expected close to observed |
| 8-K 3.01 | 1539 | 1182.5 | 1.30 (2.42) | 32.6% | 0.886 (0.777) | yes |
| 8-K 4.01 | 530 | 412.0 | 1.29 (1.21) | 9.8% | 0.786 (0.649) | yes |
| 8-K 4.02 | 155 | 119.6 | 1.30 (0.70) | 13.1% | 0.786 (0.621) | yes |
| 8-K 5.01 | 274 | 272.5 | 1.01 (0.81) | 20.9% | 0.854 (0.563) | yes |
| DEFC14A | 33 | 30.6 | 1.08 (1.17) | 31.4% | 0.902 (0.662) | yes |
| DFAN14A | 70 | 78.3 | 0.89 (0.88) | 29.5% | 0.843 (0.748) | yes |
| PX14A6G | 156 | 147.7 | 1.06 (1.80) | 37.7% | 0.957 (0.840) | yes |
| 15-12B | 0 | 64.3 | 0.00 (0.00) | 53.2% | - (-) | no: enough events, ranks well |
| 15-12G | 379 | 251.9 | 1.50 (3.53) | 29.8% | 0.866 (0.559) | yes |
| 15-15D | 9 | 14.8 | 0.61 (0.42) | 6.7% | 0.739 (0.644) | no: enough events |
| 25-NSE | 518 | 494.4 | 1.05 (1.57) | 24.4% | 0.848 (0.588) | yes |
| 25 | 59 | 61.1 | 0.97 (1.35) | 8.8% | 0.723 (0.501) | yes |

The model's log loss is below the industry share's for every type, and it ranks companies
better than their own past for every type with events. Its weak point is level: a year's shift
moves rare types' counts more than the model can know (8-K 1.03's forecasts, shifted to fit 2022,
expected 45 filings in 2023, and 90 came).

**The check's result** (2026-12-19, run once with the owner's OK; the log's one entry). 68,958
forecasts at the starts of the 11 quarters from 2024-01-01 to 2026-07-01, with the calibration
fitted on both validation years, 97 minutes on 8 laptop cores (no training). 20 of 21 types
pass and are shown:

| Type | Had one | Expected | Observed / expected (industry's) | Skill over industry | AUC (own past's) | Passes |
|---|---:|---:|---:|---:|---:|---|
| NT 10-K | 1840 | 2100.3 | 0.88 (1.06) | 43.9% | 0.955 (0.761) | yes |
| NT 10-Q | 3031 | 3018.8 | 1.00 (0.85) | 39.4% | 0.937 (0.852) | yes |
| 10-K/A | 1875 | 1915.0 | 0.98 (0.94) | 16.3% | 0.824 (0.645) | yes |
| 10-Q/A | 559 | 861.8 | 0.65 (0.57) | 10.1% | 0.765 (0.630) | yes |
| 8-K 1.02 | 2374 | 2359.7 | 1.01 (1.03) | 8.6% | 0.743 (0.614) | yes |
| 8-K 1.03 | 233 | 247.6 | 0.94 (1.16) | 29.0% | 0.912 (0.703) | yes |
| 8-K 2.04 | 358 | 381.9 | 0.94 (1.11) | 12.3% | 0.810 (0.635) | yes |
| 8-K 2.05 | 713 | 852.5 | 0.84 (1.09) | 4.2% | 0.773 (0.789) | yes |
| 8-K 2.06 | 155 | 143.2 | 1.08 (0.93) | 3.8% | 0.728 (0.668) | yes |
| 8-K 3.01 | 3945 | 4511.0 | 0.87 (1.33) | 28.4% | 0.894 (0.783) | yes |
| 8-K 4.01 | 1768 | 1506.7 | 1.17 (1.19) | 9.8% | 0.770 (0.623) | yes |
| 8-K 4.02 | 414 | 414.8 | 1.00 (0.54) | 14.1% | 0.789 (0.614) | yes |
| 8-K 5.01 | 1031 | 884.9 | 1.17 (0.98) | 19.0% | 0.838 (0.547) | yes |
| DEFC14A | 100 | 111.1 | 0.90 (1.07) | 32.9% | 0.916 (0.674) | yes |
| DFAN14A | 267 | 297.8 | 0.90 (1.03) | 23.6% | 0.834 (0.729) | yes |
| PX14A6G | 419 | 539.2 | 0.78 (1.07) | 30.7% | 0.948 (0.861) | yes |
| 15-12B | 0 | 133.2 | 0.00 (0.00) | 60.7% | - (-) | no: enough events, ranks well |
| 15-12G | 1052 | 1013.3 | 1.04 (1.78) | 28.2% | 0.869 (0.505) | yes |
| 15-15D | 50 | 49.2 | 1.02 (0.86) | 6.8% | 0.748 (0.556) | yes |
| 25-NSE | 1406 | 1647.0 | 0.85 (1.05) | 24.7% | 0.864 (0.551) | yes |
| 25 | 195 | 200.4 | 0.97 (1.20) | 8.4% | 0.755 (0.518) | yes |

With the shift fitted on both years, levels were closer than in 2023: 17 of the 20 within 0.85
to 1.18. The weak spots, as the rules allow them: 10-Q/A passes only by being no further off
than the industry share (its forecasts expected 862 filings and 559 came; the share's were off
by more, 0.57); PX14A6G's expected 539 and 419 came, and 8-K 2.05's 853 and 713. 8-K 2.05 is the one type the company's own past
ranks better (AUC 0.789 against 0.773), and its and 8-K 2.06's gains over the industry share are
small (4.2%, 3.8%). 15-12B fails with no filings: SEC's own submissions data has almost none
after 2022 (in 40,000 companies' files, 64 in 2021, 19 in 2022, none since), while 15-12G and
15-15D go on, so the model, which saw about 230 a year until 2021, still expects them. It isn't
shown.

**In production** (the timeline-forecast CronJob, 08:10 UTC, parser image; `filings_timeline.
nightly`, `filings-timeline-forecast`). Each watchlist company's forecast from its
`company_events` before the run, calibrated by `filings_common/timeline_forecast.json` (the
validation file with the check's results and its `passed` list), into `timeline_forecasts`: one row a company a
day, the calibrated and the model's own chances for all 21 types, 30 days kept plus each
quarter's first day's, to compare later with what came. Repeatable (its random draws are seeded
by company and day). It refuses a calibration fitted for another model, and the image's smoke
test runs that check on every build. `companies.sic` (from the submissions API discovery
already reads) gives the industry share. Memory: 32 futures drawn together held up to 192 MiB
for a busy company (the drawn events' keys and values grow with futures times events), so
they're drawn 8 at a time, the same draws in distribution, and events are read as plain rows:
148 MiB at most on the dev database, under the job's 160 MiB limit; the heaviest of the other
400 watchlist companies (traced from the bulk data) needs less than the heaviest dev one. Time:
94 seconds for the 99 dev companies, the heaviest filers, on an idle laptop (146 MiB), so under
10 minutes for the watchlist; longer on the VM. Alerts: "Timeline
forecasts failing" (a company failed) and "Timeline forecasts not made" (no company forecast in
50 hours), dashboard panel 40.

**Shown** (`filings_common.forecasts`, `GET /companies/{ticker}/forecast`, the company page,
the About page), by the rules above: only the 20 types that passed; as
filings ("8-Ks reporting item 4.02 (...) followed filing timelines like this one within 90 days
in 2% of cases"); beside the shares for all companies and the industry group; with the check's
numbers for the type; "under 1%" below 1%; by company only, never in alerts.

**Similar companies: not built.** The plan had company embeddings for a "similar companies"
list: the model's summary after each of a company's events in the past year, averaged. Across all
7,040 companies filing at the start of 2023, 22.4% of a company's 10 nearest neighbours shared
its SIC major group (13.9% its 4-digit code), against 7.1% (2.6%) by chance and 19.9% (12.9%) for
plain shares of each filing type. Among the 499 watchlist companies, the only ones production
has timelines for, it was 6.3% against 3.8% by chance and 5.2% for the shares: large companies'
filing patterns say little about their business, so the list would look arbitrary. It doesn't
earn its place.

### What follows an unusual filing (2026-12-24)

"Unusual" says a filing is rare for its company, not what that could mean, and the owner found
the mark hard to use without a direction. A direction for the stock is out of reach (the model
has never seen a price) and would be investment advice. What SEC's records can say is which
filings came next, after others like it. An unusual filing now carries that: "8-Ks reporting
item 5.04 were followed within 90 days by a completed acquisition or sale in 24% of cases,
against 5% usually".

**How it's counted** (`filings_timeline.follows`, `filings-timeline follows`; counting, no
model). A case is a company's first filing of a kind in at least a year: an 8-K by item, a Form 4
by its trade. It was followed by a kind of later filing if at least one came more than a day and
at most 90 days after. "Usually" is the share of 90-day stretches, one starting every 30 days,
with one. 21 kinds of later filing count, chosen beforehand as what a reader could call a
direction (`filings_common.follows.KINDS`): scheduled reports, which follow everything, aren't
among them.

- **Large companies only.** A late report comes in 10% of all companies' stretches and 1% of
  large ones', so counts for all would mislead on a watchlist of large ones. Counting today's
  watchlist would mislead too, since it is made of companies that did well. A company counts for
  three years after an S-3ASR, a registration only companies with about $700 million of stock in
  public hands may use: its size then, whatever became of it. 74% of the watchlist companies
  filing at the end of 2023 qualify.
- **Only clear differences are listed.** On 2006-2021: at least 100 cases, a share of at least 5%, at
  least twice the usual odds (or half, for what comes less often), 1.5 times the odds usual for
  the same companies, and 1.5 times at the near end of a 95% interval that resamples companies.
  Then on 2022-2023, with at least 10 cases: still 1.5 times the usual odds. The numbers shown
  are both periods' together. The thresholds were settled after seeing counts from both, so
  2022-2023 is a consistency check, not a blind one. The test years weren't used.
- **An 8-K with a decisive item counts as that item alone** (a bankruptcy, a change in control,
  a delisting notice, in that order), in the counts and on the site. The first version didn't do
  this and was wrong: 17% of 8-Ks on completed acquisitions were followed by the end of a
  listing, which reads like news about the buyer. It was 89% for those that also reported such
  an item, mostly filed by the company bought, and 3%, the usual share, for the rest.
- **Kinds that mix different news are left out**: Form 4s of another kind of transaction (codes
  D, J: shares given up in a merger, or moved to a trust) and 8-Ks on a major agreement (a
  merger's or a loan's).

| After | Cases | Followed by | Share | Usually | 2022-2023 only |
|---|---:|---|---:|---:|---:|
| 8-K 2.04 (debt due early) | 255 | debt due early again | 14.9% | 0.5% | 2 of 18 |
|  |  | listing or registration ends | 12.2% | 3.1% | 2 of 18 |
|  |  | major agreement ends | 12.2% | 4.5% | 2 of 18 |
|  |  | completed acquisition or sale | 11.4% | 4.9% | 2 of 18 |
|  |  | delisting notice | 9.8% | 1.6% | 2 of 18 |
|  |  | late report | 5.9% | 0.8% | 2 of 18 |
| 8-K 3.01 (delisting notice) | 492 | listing or registration ends | 43.9% | 3.1% | 36 of 86 |
|  |  | another such notice | 15.0% | 1.6% | 11 of 86 |
|  |  | late report | 11.0% | 0.8% | 6 of 86 |
|  |  | debt due early | 5.9% | 0.5% | 3 of 86 |
|  |  | bankruptcy | 5.1% | 0.2% | 5 of 86 |
| 8-K 3.02 (unregistered stock sale) | 1,506 | another one | 27.2% | 3.5% | 45 of 192 |
|  |  | completed acquisition or sale | 14.5% | 4.9% | 15 of 192 |
| 8-K 3.03 (holders' rights changed) | 1,362 | merger or tender offer filing | 10.2% | 4.6% | 9 of 125 |
|  |  | unregistered stock sale | 7.9% | 3.5% | 11 of 125 |
| 8-K 4.01 (auditor change) | 393 | amended report | 8.9% | 3.3% | 2 of 51 |
|  |  | another auditor change | 8.1% | 0.6% | 4 of 51 |
| 8-K 4.02 (past statements withdrawn) | 190 | amended report | 49.5% | 3.3% | 15 of 21 |
|  |  | late report | 24.2% | 0.8% | 4 of 21 |
|  |  | delisting notice | 17.4% | 1.6% | 2 of 21 |
| 8-K 5.01 (change in control) | 676 | listing or registration ends | 73.8% | 3.1% | 68 of 85 |
|  |  | less: officer change, agreement, insiders' trades | | | |
| 8-K 5.04 (employee plan's trading pause) | 310 | completed acquisition or sale | 23.9% | 4.9% | 4 of 13 |
|  |  | listing or registration ends | 17.1% | 3.1% | 1 of 13 |
|  |  | merger or tender offer filing | 15.8% | 4.6% | 3 of 13 |
|  |  | delisting notice | 13.6% | 1.6% | 1 of 13 |
|  |  | major agreement ends | 13.6% | 4.5% | 1 of 13 |
|  |  | change in control | 13.2% | 0.9% | 1 of 13 |
| Form 4 purchase | 4,334 | another insider purchase | 34.6% | 19.6% | 225 of 567 |

Nothing stood out after 20 other kinds, among them officer changes, restructurings, impairments,
and insiders' sales, gifts, awards, option exercises and tax withholding.

**What it doesn't do.** Most unusual filings get no direction: of the 188 in production on
2026-12-24, about one in six would, because 120 are Form 4s other than purchases. Their pages
say that nothing in particular tends to follow, which is an answer too. Small groups are weak
evidence (a blackout notice had 13 cases in 2022-2023).

**Shown** (`filings_common.follows`; `timeline_score.follows` in the API, for unusual filings
only; the filing page; one line in lists, from a share of 10% up; the About page), by the
forecasts' wording rules: filings, never conduct; each share beside the usual one; "under 1%"
below 1%; said to be counts of many companies' past filings, not a forecast for this one; never
in alerts. It differs from a company page's forecast on purpose: the forecast reads the
company's whole history, and this only says what came after one kind of filing.

**Filtering by it:** the latest filings and the Atom feed can keep to the filings with a line in
lists (`followed=true`, `follows.marked`), 32 of the 188 above. They stay in date order: filings
are filtered by kind, and neither they nor companies are ranked by what may follow.

### Rising and falling forecasts (2026-12-24)

A company page's forecast said how likely a rare filing is, not whether that is changing. It now
marks the chances that rose (▲) or fell (▼) since about a month before, with the earlier one:
"▲ 8%, from 2%". Three things had to be sorted out first.

**A month before.** The newest forecast is compared with the latest one made 28 to 35 days
earlier with the same model and method. Forecasts began on 2026-12-24, so a company without one
from then also gets the one the job would have made 30 days before, from the events before that
day (`made_on` that day, `made_at` when it was really made). That also covers new companies, and
nights the job was down. The job keeps 35 days of forecasts instead of 30.

**Noise.** A chance is an average over 32 simulated futures, so two forecasts of one day differ.
Measured on the 99 dev companies, four runs for the day and four for 30 days before (20 types,
1,980 chances): a rule of one percentage point and 1.5 times the odds marked 198 chances in a
month, and 69 between two runs of the *same* day. A third of the arrows would have been noise,
most of them for one type (item 1.02: 34 in a month, 32 by chance). Each forecast now also keeps
its standard error (`timeline_forecasts.errors`, from the spread over the futures), and a move
must be 2.5 times the difference's: 115 in a month, 1.4 by chance, and in 97% of them the other
runs agreed. More futures would cut the noise too, at two to four times the job's time, and
would change the forecasts the test years checked.

**The season.** 61 of the 99 companies' chances of an amended annual report rose between
November 24 and December 24, 2026, because annual reports are coming. That is true but says
nothing about one company. So the typical move of each type (the median change of the log-odds
over all companies forecast both days, at least 20) is set aside: if less than 1.5 times the odds
is left, the page shows no arrow and says "up from under 1%, as at most companies"
(`trend_shared` in the API). Of the 142 moves on the dev watchlist, 56 were shared; 54 of the 99
companies have an arrow, mostly one or two.

**Do the arrows mean anything?** On the validation years (48,799 pairs of forecasts a quarter
apart, the passed types; without the noise condition, since those runs didn't keep errors):

| | Chances | A quarter before | Then | Had the filing |
|---|---:|---:|---:|---:|
| rising, beyond the typical move | 69,172 | 2.5% | 8.7% | 9.3% |
| falling, beyond the typical move | 70,818 | 8.2% | 2.0% | 2.4% |
| rising, shared | 15,190 | 2.7% | 6.6% | 6.4% |
| falling, shared | 18,278 | 6.7% | 2.4% | 2.3% |

What followed matched the newer chance, not the older one. These are the years the calibration
was fitted on, which fixes each type's average but not which companies rise or fall; a month
apart wasn't measured. By type it holds for most; item 4.02 is the exception (rising from 2.0% to
7.2%, 2.9% came), and items 2.06 and Form 15-15D had too few cases to say. The test years weren't used.

**Shown** by the forecasts' wording rules, on company pages only: arrows in the text's own color,
since a rise isn't bad news by itself; no arrows in lists or alerts, and no ranking by change. A
chance that fell below 1% stays in view instead of being folded away with the others.

**Cost.** The nights that make the earlier forecasts take twice as long: every one of the first,
then about one in six until late January 2027, when the real ones reach back far enough. 99
companies took 3 minutes on the laptop; the 499 in production took 11 minutes for one forecast
each. Memory stays the same: under a hard limit of 160 MiB, the job's own, it peaked at 128 MiB.

### In plain language

- **A point process** is a model of when things happen. Instead of predicting a value, it
  predicts how likely an event is at each moment, given everything before it. A **Hawkes
  process** is the classical kind in which each event makes more events likely for a while
  (one insider's purchase makes a second insider's purchase more likely).
- **Expectation-maximization (EM)** fits a Hawkes model by turns: share each event out
  between its possible causes (the background, or each earlier event) in proportion to what
  each adds to its intensity, then set every parameter to what its share explains. Each round
  can only improve the fit.
- **Iterative proportional fitting** sets a table of factors one table at a time, so the
  events the model expects in each cell match the events seen there.
- **A transformer** is the neural network behind language models. Here its "words" are events,
  so it learns patterns such as "this company's insiders sell in the two weeks after earnings"
  without being told.
- **Attention** is how a transformer reads: each event weighs every earlier one by how
  relevant it looks and sums what they say. **Causal** means it only ever looks back.
- **An embedding** is a short list of numbers the model learns for each value of an input
  (each event type, each hour of the day), so similar values can end up with similar numbers.
- **An epoch** is one pass over the training data. **Early stopping** keeps the model from the
  epoch that did best on the validation years, before it starts memorizing the training years.
- **Seeding** a table fills it once with history that already exists, so the model has a
  past to read on its first day.
- **numpy** is Python's standard library for arrays of numbers. **PyTorch** is a library for
  training neural networks; it is large, so it's only installed where the model is trained.
- **Kaggle** (owned by Google) offers free notebooks with a GPU, limited to a number of hours a
  week, with no payment details.
- **A GitHub Release asset** is a file attached to a tagged release of the repository: free,
  public, and kept out of git history.
- **Selecting on the outcome** means judging a forecast only where things turned out a
  certain way. Judging burst forecasts only where no burst came favors whoever predicted the
  fewest bursts.
- **A wheel** is the file Python packages are installed from: the code, ready to install with
  `pip`, without the rest of the repository.
- **A forward pass** is running a trained network on an input to get its output, without
  changing its weights. Training needs more (the gradients); production needs only this.
- **Monte Carlo** means estimating a chance by playing out many random possibilities and
  counting. Here each one is a possible next 90 days of a company's filings.
- **Log-odds** are a way of writing a chance p as log(p / (1 - p)), so that shifting them by a
  fixed amount raises or lowers every chance of a type in proportion, small ones staying small.
- **Log loss** scores forecasts of yes-or-no outcomes: it punishes a confident miss heavily, and
  lower is better. **Skill** is how much lower it is than a plain forecast's, as a share.
- **AUC** (the area under the ROC curve) is the chance that a company that had the filing was
  given a higher forecast than one that didn't: 0.5 is guessing, 1 is perfect ranking.
- **A SHA-256** is a fingerprint of a file: any change to the file gives a different one, so
  comparing them shows a file arrived intact.

## Alternatives considered

- **The Hawkes model alone.** Simpler and easier to explain, but it can't learn interactions
  between event types that nobody wrote down. It is built anyway, as the baseline the neural
  model has to beat.
- **Gradient-boosted trees on hand-made features.** Strong on tabular data, but every feature
  ("days since the last purchase") would be written by hand, and they give no likelihood to
  compare with the baselines.
- **One request per company to SEC's submissions API** instead of the bulk archive: more than
  20,000 requests (one per issuer, plus the older pages of long histories), over an hour at the
  shared limit of 5 a second, against one.
- **Training on the laptop's CPU.** Possible for a model this size, but slow to iterate on;
  Kaggle's GPU is free.
- **Weights in git, Git LFS, R2 or Hugging Face.** In git, every retrain adds megabytes to the
  history; LFS has a small free quota; R2 would need a public bucket or a credential in CI;
  Hugging Face is one more account. A release asset needs none of these.

## Consequences

- One more workspace package (`filings-timeline`) and, from phase 3, numpy in the parser and
  discovery images.
- 2.4 GB of downloads on the laptop (in `~/.cache/filings/timeline`, not in the repository).
- The model has to be retrained as new quarters arrive (phase 5 adds a calibration check that
  says when it has drifted).
- Forecasts of adverse events about named companies carry a reputational risk; the wording rules
  above are the mitigation, and they are part of the review of phase 4.
