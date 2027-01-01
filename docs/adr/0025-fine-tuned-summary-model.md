# ADR-0025: Our own fine-tuned model for 8-K summaries

- **Status:** Accepted
- **Date:** 2026-12-31 (proposed 2026-12-28)

## Context

The 8-K summaries are the weakest machine-learned part of Filingwire. Production uses Llama 3.2 3B
as published, with a prompt (ADR-0010):

- **Quality.** On 22 labeled 8-Ks it states 86% of the facts a correct summary needs, and 5 of the
  22 summaries claim something the filing contradicts. The errors are about who did what and which
  figure belongs to what; the grounding check (ADR-0009) can't see them, and a longer prompt didn't
  reduce them.
- **Speed.** Over the last two weeks on the A1, a summary took 185 seconds on average, and 12 of
  about 138 ran into the 10-minute limit and went to Gemini instead.

Three things have changed since ADR-0010 chose the model:

- Kaggle gives about 30 GPU hours a week for free, and the timeline model used well under one hour
  of them per run. Longer runs wouldn't help that model: its validation score stopped improving
  (ADR-0024).
- Newer small models under the Apache 2.0 license fit the same memory.
- SEC's data lists 1.44 million 8-Ks since 2006, 61,000 to 69,000 in each full year since 2019, so
  there is plenty to learn from.

The limits: $0, no new service, and the model server's 3 GiB of memory (the budget has about 26 MiB
to spare, ADR-0017).

## Decision

We will fine-tune a small open model to write 8-K summaries, and deploy it in place of the current
one **only if it passes a test fixed in advance**. Five steps, each its own pull request. Steps 1
and 3 can end the project early, with something learned and nothing deployed.

| Step | What | Where it runs |
|---|---|---|
| 1 | The test set, then today's model against newer ones as published | Laptop |
| 2 | Training data: 8-Ks from SEC, summaries by a large open model, filtering | Laptop, Kaggle |
| 3 | Fine-tuning | Kaggle |
| 4 | The test, once | Laptop |
| 5 | Deployment | The A1 |

**Step 1: the test set, and models as published.**

- **150 new 8-Ks** that no prompt or model has been tuned on, from the 1,149 production has
  collected since October 2026: filed in November or December, at most one per company, with the
  rarer items over-represented. If the share of summaries with a wrong claim fell from 23% to 10%,
  150 filings would show it 91% of the time, 100 filings 75%, and today's 22 only 9% (simulated,
  McNemar's test at 5%).
- Facts and forbidden claims are labeled as in ADR-0008, before any new model has run, and the file
  is frozen. The 29 filings labeled so far become the **development set**: every choice below is
  made on them.
- **Models as published**, on the development set, with today's prompt:

  | Model | License | 4-bit file |
  |---|---|---|
  | Llama 3.2 3B (today's) | Llama 3.2 | 1.88 GiB |
  | Qwen3.5 2B | Apache 2.0 | 1.19 GiB |
  | MiniCPM5 2B | Apache 2.0 | 1.45 GiB |
  | SmolLM3 3B | Apache 2.0 | 1.78 GiB |

- **Stop here** if one of them already makes few wrong claims: switching to it means changing a few
  lines, and training would have little left to fix. Otherwise the best becomes the model we train.

**Step 2: training data.**

- **8,000 8-Ks filed from January 2019 to November 2025**, so every development and test filing is
  newer than every training filing. At most three per company, half from large companies, with the
  rarer items and the "who did what" items (5.02, 5.07) over-represented. About 24,000 requests
  through the shared EDGAR client; at 4 a second (production uses up to 5, SEC allows 10) that is
  under two hours. The production parser and prompt builder turn them into the same prompts the
  live model gets.
- **A large open model writes the summaries** (the "teacher") on Kaggle: Qwen3.8 27B (Apache 2.0,
  15.4 GiB at 4 bits, split over Kaggle's two 16 GB GPUs) or Gemma 4 12B (Apache 2.0), whichever
  makes fewer wrong claims on the development set. If neither clearly beats the small models, stop:
  a student learns its teacher's mistakes.
- **Not Gemini,** although it already writes some of our summaries: its terms don't allow using the
  service to develop competing models. **Not Claude either:** Anthropic's guidance prohibits using
  its outputs as training targets without written permission. An AI assistant may label the test
  filings and read the final summaries, because those only measure models; none of it is trained on.
- **Filtering.** Each filing gets two drafts. A draft is dropped if it breaks the schema, has a
  number or name the filing doesn't, or if the other large model finds a sentence the filing
  doesn't support. That check only filters training data; it never scores a model.
- **Speed first.** 50 filings are timed before the rest. If all 8,000 would need more than 30 GPU
  hours, fewer are used.

**Step 3: fine-tuning.**

- LoRA: small added matrices are trained and the original weights stay as they are. It learns only
  from the summary, not from the filing's text.
- 300 training filings are held out to decide when to stop. A few settings are tried, and the
  development set picks between them.
- **A second round, if wrong claims remain:** the tuned model writes drafts for training filings,
  and learns to prefer a draft that passed the filter over one of its own that didn't (DPO). It is
  kept only if the development set improves.
- Runs save checkpoints, since a Kaggle session ends after 12 hours. No training on the laptop.

**Step 4: the test, once.** The final model, converted to the 4-bit file the server would run,
summarizes the 150 test filings. So do today's model and the best published one from step 1. The
summaries are shuffled and read against their filings without knowing which model wrote them. An
AI assistant reads them all; a person re-reads 30 picked at random, and the two have to agree on at
least 27. The new model passes only if all of these hold:

| | Must be |
|---|---|
| Summaries with a wrong claim | Fewer than today's model, p < 0.05 (McNemar), and no more than the best published model |
| Facts stated | At least today's share |
| Summaries that break the schema, or have numbers the filing doesn't | No more than today |
| Median time per 8-K, on two CPU cores | No more than today |
| Peak memory | At most 2.6 GiB (today's is 2.55) |
| Earnings-call summaries (same server, ADR-0022) | Recall and forbidden claims no worse than today |

If it fails, nothing is deployed and the result is written up here. A published model that passes
the same table can be deployed instead.

**Step 5: deployment.** The file becomes a GitHub Release asset with its SHA-256 pinned, like the
timeline model; the four candidates are all under GitHub's 2 GiB limit per file. `llm.yaml` gets
the new URL, hash and name. Every summary already records its model, so old and new can be told
apart, and rolling back means reverting one commit. The About page's list of models is updated.

## Step 1 result (2027-01-01)

All four models summarized the 29 development filings with today's prompt, on llama.cpp build
b11434 (production's). Each summary was read against its filing, and counted as wrong if a reader
would come away with a wrong fact:

| | Summaries with a wrong claim | Listed facts stated |
|---|---|---|
| Llama 3.2 3B (today's) | 8 of 29 | 88% |
| Qwen3.5 2B | 11 of 29 | 91% |
| **MiniCPM5 2B** | **3 of 29** | **93%** |
| SmolLM3 3B | 15 of 29 | 82% |
| Second run: Llama 3.2 3B | 9 of 29 | 94% |
| Second run: **MiniCPM5 2B** | **3 of 29** | **92%** |

- Over both runs MiniCPM5 did better than today's model on 10 filings and worse on 2 (sign test,
  p = 0.04).
- In the second run, on the same kind of Kaggle machine (4 x86 threads), it was faster on all 29
  filings (median 73 seconds against 98), and the server's peak memory was 2.6 GiB against 3.8.
  These numbers only compare the two models: the A1 hasn't been measured.
- **The automatic score misses most wrong claims.** It knows only the ones listed in advance: in
  the second run it found 4 of Llama's 9 and none of MiniCPM5's 3. Step 4 has to rest on reading.
- **Limits.** 29 filings is few. An AI assistant did the reading, and no person has checked it. The
  model names were hidden for MiniCPM5 and SmolLM3 in the first run and for both models in the
  second, but not for Llama and Qwen in the first, and the models' habits are partly recognizable.

## Test result for MiniCPM5 as published (2027-01-01)

Step 1 left one published model that clearly beat today's on the development set, so it took the
test that step 4 describes: MiniCPM5 2B and today's model each summarized the 150 test filings
once. The rules for reading were written down before any summary existed.

**MiniCPM5 did not pass.** It made fewer wrong claims, but the difference just misses the limit set
in advance (p = 0.052, not below 0.05). Nothing is deployed.

| | Llama 3.2 3B (today's) | MiniCPM5 2B | Condition |
|---|---|---|---|
| Summaries with a wrong claim | 26 of 150 (17%) | 15 of 150 (10%) | **Not met:** fewer, but p = 0.052 |
| Listed facts stated | 623 of 750 (83%) | 653 of 750 (87%) | Met |
| Summaries that break the schema | 0 | 0 | Met |
| Summaries with a number the filing doesn't have | 6 | 4 | Met |
| Median time, 4 x86 threads on Kaggle | 134 s | 100 s | Met there; the A1 isn't measured |
| Peak memory of the server, same machine | 3.8 GiB | 2.6 GiB | The A1 isn't measured |
| Earnings-call summaries | | | Not run |

- **Filing by filing:** only today's model was wrong on 19, only MiniCPM5 on 8, both on 7. The
  difference is 7 percentage points, with a 95% range of 1 to 14.
- **The result doesn't hang on close calls.** Five summaries had been marked as borderline, and not
  counted, before the names were revealed. With all five counted it would be 29 against 17, and p
  would be 0.0501.
- **The test was too small for this difference.** It was planned for a fall from 23% to 10%. Today's
  model was wrong on 17% instead, and 150 filings show a fall from 17% to 10% only half of the
  time. About 300 would show it 83% of the time.
- **What goes wrong:** votes at shareholder meetings (item 5.07) and quarterly results (2.02) are
  the most common places for both models. Typical errors are a figure given to the wrong person,
  period or vote.
- **Limits.** An AI assistant did the reading, with the names hidden. The re-reading of 30 summaries
  by a person is still to be done. Two verdicts missing from the first saved batch were added before
  the names were revealed.
- The 150 filings are used up for these two models. Another try needs new filings, and its size
  fixed in advance.

## Alternatives considered

- **A bigger model on the A1.** Qwen3.5 4B is 2.55 GiB before its working memory, too close to the
  3 GiB limit, and it would be slower than today's.
- **Gemini for every 8-K.** Better summaries, but a free quota that has changed several times would
  become a hard dependency, with nothing behind it.
- **Training the timeline model for longer.** It stopped improving after 10 passes over the data.
- **A timeline model that reads the filings' text.** Promising, but it needs memory the server
  doesn't have, and its test years (2024 to 2026) have been used. Worth revisiting once there are
  enough newer filings.
- **More prompt rules.** Tried in ADR-0010; they didn't reduce wrong claims.

## Consequences

- If it works, summaries make fewer wrong claims at the same cost and memory, and the project has a
  language model trained, tested and deployed end to end.
- It may not work. A 2 to 3 billion parameter model could keep making these mistakes whatever it
  learns from; steps 1 and 3 are there to find that out cheaply.
- The large model's errors that slip past the filter are taught to the small one.
- A model tuned on 8-Ks could get worse at earnings calls. If only that check fails, llama.cpp can
  apply a LoRA per request, so the 8-Ks could use the tuned version and calls the original. That
  would need its own memory measurement.
- New Python libraries (Transformers, PEFT, TRL) are used in the Kaggle notebook only. No image and
  no service gets them.
- The runbook gains a section on retraining and rolling back.

## Tools in plain language

- **Fine-tuning:** taking a model that already reads and writes English, and training it further on
  examples of one job.
- **Teacher and student (distillation):** a large model that is too big for our server writes the
  examples, and a small model that fits learns from them.
- **LoRA:** a way to fine-tune that trains a small add-on instead of the whole model, so it fits on
  a free GPU.
- **DPO:** training on pairs, one good answer and one bad, so the model learns which to prefer.
- **4-bit file (quantization):** the model's numbers stored with less precision, about a quarter of
  the size, so it fits in memory and runs faster.
- **McNemar's test:** a check of whether two models' error counts on the same filings differ by more
  than luck.
