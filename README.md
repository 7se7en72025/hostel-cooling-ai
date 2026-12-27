# Hostel Cooling AI

[![Tests](https://github.com/7se7en72025/hostel-cooling-ai/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/7se7en72025/hostel-cooling-ai/actions/workflows/tests.yml)

Many hostel rooms in India have a fan, a window and a curtain, but no air conditioner. This project plans how to use them hour by hour: it learns what each student likes, predicts how the room will heat up, and balances comfort against electricity.

![Live view of 300 simulated rooms carrying on while the server is stopped](docs/images/live-demo.jpg)

*300 simulated rooms following their last plan while the server is stopped. Run it with `python tools/live_demo.py` after building the C++ planner.*

```mermaid
flowchart LR
    S[Student's message] --> L[Local language model] --> C[Student confirms] --> P[Preferences]
    W[Weather forecast] --> E[C++ planner]
    P --> E
    R[Room agents] -- readings --> F[Room service] --> J[(Crash-safe log)]
    F --> E -- 12-hour plans --> R
```

| Part | What it does | Checked by |
|---|---|---|
| [C++ planner](native/planner.cpp) | Plans 12 hours for one room in under 0.2 ms, 345 to 503 times faster than the Python version | Identical results to Python on 7,200 random cases, plus memory and thread sanitizers |
| [Room service](hostel_cooling/fleet.py) | Handles 10,000 connected rooms on one laptop | A load test that kills the server: none of 257,511 acknowledged readings was lost |
| [Standby server](hostel_cooling/standby.py) | Keeps a live copy on a second computer and takes over by itself | The same load test: 12 s to take over, and no acknowledged reading lost in any room that came back |
| [Fault simulator](tools/simulate_faults.py) | Replays random power cuts, broken links and destroyed computers from a seed | Found three real bugs; [catches 16 of 21 planted ones](tools/plant_bugs.py) |
| [Roommate planning](hostel_cooling/roommates.py) | Balances up to four people who want different temperatures | 20 simulated weeks of real Pilani weather |
| [Language model](hostel_cooling/local_model.py) | Turns a message into preferences with Qwen3-4B, on your own computer | 24 test phrases, 17 understood exactly, so the student confirms every change |

The language model never controls anything. It only proposes preferences, and every fan, window and curtain setting comes from a fixed list of allowed actions.

**All rooms, students and savings here are simulated.** Nothing has been tested in a real hostel. Read about [the fault that changed the study's main result](#corrected-the-fan-switched-off-in-extreme-heat) before quoting any energy number.

**Jump to:** [run the app](#start-the-complete-application) · [C++ planner](#c-planner) · [roommates](#roommates-who-want-different-temperatures) · [room service](#room-service-for-thousands-of-rooms) · [corrected result](#corrected-the-fan-switched-off-in-extreme-heat) · [run the tests](#run-the-tests) · [course submission](#submission-and-evidence)

More: [room service design](docs/ROOM_SERVICE.md) · [methods](docs/METHODS.md) · [literature](docs/LITERATURE.md)

This began as a project for **CE F417: Applications of AI in Civil Engineering** and **CE F423: Green Buildings and Energy Conservation**. The submitted study, models and course baselines are kept in the repository.

## Start the complete application

### Quick demo without the model download

On Windows with Python 3.11+, run these commands from the checkout:

```powershell
.\setup.bat -DemoOnly
.\open-project.bat -Backend offline
```

The demo includes recommendations, 15-minute room simulation, explicit-phrase preference memory, pilot CSV calibration and the submitted comparison. A new full study and the interactive generic LLM controller require a model. On other operating systems, install `requirements.txt` and run `python -m hostel_cooling serve --backend offline`.

### Offline forecast comparison

Run a standalone synthetic six-hour example from the checkout with Python 3.11+.

```powershell
python -m hostel_cooling.replay --horizon 4 --beam-width 8
```

Both controllers start in the same room and apply one action per hour. The exact one-hour controller checks every legal action. The rolling planner anticipates the student's return at 18:00 and sunset, assumes current weather persists, and replans each hour. It misses the outdoor warming at 18:00. Try `--beam-width 1` to reduce search work or `--horizon 1` to reproduce the baseline.

Compare lower realized cost (including switching), fan Wh and higher modeled comfort (0–100, occupied quarter-hours only). Each evaluation scores one hourly action from one candidate state. Each forecast's lower bound and cost bracket its optimal predicted cost. This separate simulation provides no measured savings or student feedback.

### C++ planner

`native/planner.cpp` is a C++17 version of `hostel_cooling/planner.py` for planning many rooms at once. It is optional: the web app uses the Python planner. Build it with CMake and a C++ compiler, then test and time it:

```powershell
cmake -S native -B build/native
cmake --build build/native --config Release
python -m unittest tests.test_native
python tools/bench_planner.py --rooms 10000
```

| 12-hour plan, beam width 8 | Python | C++ |
|---|---:|---:|
| One plan, one thread | 62 ms | 0.17 ms |
| Plans per second, 16 threads | not measured | about 80,000 |
| 10,000 rooms, replanned hourly for 24 hours | not measured | 3 to 4 s |

Measured on an AMD Ryzen 7 7435HS laptop (8 cores, 16 threads). Timings vary between runs: over four runs the one-thread speedup was 345 to 503 times, and 16 threads made 80,000 to 93,000 plans a second. The rooms are synthetic and share the planner's own model and a perfect forecast, so this measures speed, not savings or comfort.

- **Same answers:** 4,800 random rooms and 2,400 random shared rooms were compared with the Python planners. All 6,994 solved cases gave the same schedule and cost to the last bit, and both rejected the other 206.
- **Why it is faster:** besides being compiled, it computes everything that does not depend on indoor temperature once per hour and action, then reuses it for every beam entry.
- **Memory and thread checks:** `native/check.cpp` feeds the engine random and damaged input. GitHub runs it under address, undefined-behaviour and thread sanitizers.
- **Bad data:** each room is checked separately. NaN or out-of-range readings give that room an error status and leave the others unchanged.

### Roommates who want different temperatures

`hostel_cooling/roommates.py` plans one fan, window and curtain for up to four people. Each person has their own target, tolerance and hours for studying, sleeping and being away. The strictest sleeper caps the fan. `fairness` runs from 0 (lowest average discomfort) to 1 (best for whoever is worst off), with 0.5 as the default. The C++ engine includes the same planner. In the web app, open **Use a city forecast** and tick **Plan for roommates**.

```powershell
python tools/study_roommates.py --output build/roommates.json
```

This runs two simulated roommates through 20 weeks of real Pilani weather ([Open-Meteo](https://open-meteo.com/), CC BY 4.0). Rooms, people and reactions are simulated. Changes are against planning for the average of the two preferences, with 95% bootstrap intervals over weeks.

| Preferred temperatures | Plan for | Average discomfort | Worst-off person's discomfort | Fan Wh/day |
|---|---|---:|---:|---:|
| 3 °C apart | Average preference | 59.6% | 77.5% | 477 |
| | Cooler person only | +4.3 [2.1, 6.6] | +4.8 [0.2, 10.0] | +42 |
| | Warmer person only | +6.3 [4.1, 8.9] | +10.7 [5.1, 16.8] | -79 |
| | Both, fairness 0.5 | -0.3 [-0.9, 0.2] | -0.5 [-1.5, 0.4] | -17 |
| 5 °C apart | Average preference | 72.1% | 95.3% | 477 |
| | Both, fairness 0.5 | -4.3 [-5.4, -3.3] | -2.9 [-5.4, -1.0] | -58 |

Planning for one person hurts the other. Averaging preferences works about as well as the fair planner at 3 °C apart, and worse at 5 °C. Pilani heat leaves someone uncomfortable most of the time under every plan.

### Room service for thousands of rooms

`hostel_cooling/fleet.py` is a server that takes live temperature readings over TCP and sends each room a 12-hour plan from the C++ planner. Each room runs `hostel_cooling/room_agent.py`, which follows the plan, checks every setting itself and carries on alone when the server is gone. Build the C++ planner first, then:

```powershell
python -m hostel_cooling.fleet
python tools/load_fleet.py --rooms 10000
python tools/simulate_faults.py --seeds 1000
python tools/load_fleet.py --rooms 10000 --every 5 --standby
```

To watch it, run `python tools/live_demo.py` and open `http://127.0.0.1:8780`. The page shows 300 simulated rooms and lets you stop the server and start it again.

To accept rooms over a network, start it with `--host 0.0.0.0 --secret-file room-secret --cert cert.pem --key key.pem`. Each room then needs its own token, printed by `python -m hostel_cooling.fleet --secret-file room-secret --token A-101`.

The load test runs the server and 10,000 simulated rooms on one laptop, each with its own connection and a reading every 5 seconds:

| Phase | Readings/s | Answered within (half / 99%) | All rooms back after |
|---|---:|---:|---:|
| Normal running | 2,000 | 9 / 20 ms | |
| Every room reconnects at once | 1,540 | 10 / 705 ms | 19 s |
| Server killed and restarted | 1,560 | 11 / 1,310 ms | 16 s |

- **Nothing acknowledged was lost:** all 257,511 readings acknowledged in that run were still there after the kill. The restarted server took 1.8 s to start and reload its log.
- **Slowest answers:** Python's garbage collector used to stop the server for up to 143 ms at a time. It now runs far less often. In normal running, 99% of answers came within 30, 180 and 203 ms in three runs before the change, and 20, 42 and 21 ms in three runs after it.
- **With a standby:** add `--standby` to run two servers. In one run, 99% of answers in normal running came within 23 ms, against 21 ms with one server just after it. When the main server was killed, the standby was in charge after 12 s. Half the rooms were back after 21 s, and 9,758 of 10,000 when the test ended after 71 s. The rest were still retrying. No room that came back had lost an acknowledged reading.
- **Limit:** with 2,000 rooms sending faster, one server handled 8,000 to 10,000 readings a second. Half the answers then took up to 0.2 s.
- **Faults:** the simulator runs the real server and rooms through power cuts, half-written files, broken connections, restarts and bad sensors, with simulated time, disk and network. A seed always replays the same way. It also destroys whole computers when there are two. It found three real bugs, all fixed and tested:
  - A reading could be lost when a room restarted while its last message was still queued.
  - A reading could be lost if power failed twice in a row. The restarted server confirmed what it had read back from memory before making sure it was on disk.
  - If power failed while the standby was taking over, both servers could stop, each expecting the other to be in charge.

The rooms are simulated and share the laptop with the server, so there is no real network. The table shows the best of three runs after the garbage collector change. In the other two, all rooms were back after 31 s and 42 s when all reconnected, and after 27 s and 26 s when the server was killed. Neither lost an acknowledged reading. Windows accepted only about 400 to 600 new connections a second here, which sets the reconnect time. By default the server listens only to its own computer. [Design and failure handling](docs/ROOM_SERVICE.md)

### Corrected: the fan switched off in extreme heat

Until December 2026 the optimizer and planners scored the fuzzy comfort vote, which stops at 3 once a room feels 4 °C from the target. Hotter than that, every setting looked equally bad, so they switched the fan off to save electricity. They now score discomfort that keeps rising. The displayed vote still runs from -3 to 3.

The submitted study in `outputs/study/` used the old score and is kept as submitted. Rerunning it with the corrected score changes its main finding:

| Three simulated weeks | Fan Wh/day | Discomfort | Acceptance |
|---|---:|---:|---:|
| Fixed schedule | 448.0 | 52.3% | 54.5% |
| Preference memory + physics + GA, as submitted | 290.7 | 54.7% | 44.6% |
| Preference memory + physics + GA, corrected | 528.1 | 52.5% | 46.5% |

The submitted 35.1% fan saving came from that fault. With the default weights the corrected controller uses 17.9% more fan electricity than the fixed schedule. Raising `energy_weight` trades some comfort for energy.

### Full local-model mode

After setup, double-click **open-project.bat**. It starts or reuses the application in local-model mode and opens your browser automatically. The local server runs in the background. If the offline demo is still running, use `.\open-project.bat -Port 8767` or stop the demo to reuse the default port.

For a terminal session, run **start.bat** or:

```powershell
python -m hostel_cooling serve
```

Open **http://127.0.0.1:8765**. The server starts or reuses the pinned local transformer automatically. No API key or paid service is required.

For a fresh Windows checkout with Python 3.11+, run **setup.bat** once. It creates a virtual environment, installs the recorded dependencies, downloads and verifies the portable inference runtime and approximately 2.5 GB model, and trains the smaller models. The default Vulkan build can use compatible GPUs. A CPU setup is also available:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Acceleration cpu
```

Model weights, binaries and private participant records stay in the ignored runtime directory. No system-wide model installation is required. Other operating systems can run llama.cpp externally and set COOLING_LLM_URL, or use the supported Ollama adapter.

## What is implemented

- Actual local transformer requests with constrained JSON, exact-message evidence quotes and validated preference updates.
- Separate participant aliases, consent, persistent activity targets, evidence history, suggestions, self-reports, export and erasure.
- A saved activity routine learner with confidence and explicit synthetic-prior/personal-history provenance.
- Exact constant-forcing 1R1C heat integration, moisture balance, ventilation/solar proxies and separate perceived fan cooling.
- Chronological noisy-data calibration, held-out prediction error and an actual persistence comparison.
- Fuzzy comfort scoring, GA selection/crossover/mutation, legal-action constraints and exhaustive optimality auditing.
- A trained and serialized neural comfort model, its source dataset and independent synthetic holdout.
- Both course comparison sets, survey/no-physics ablations, paired weather-seed contrasts and a predeclared objective-weight sweep.
- Complete request/response journals, reproducible data, submission report and executable verification scripts.

Physical sensors and actuators are outside the chosen simulated scope. The room service has only been run with simulated rooms. The application never pretends to control a real room.

## Use the application

The dashboard opens on **My room**. The **Project PDF** link opens a two-page overview of how to use it and what the simulated study found. To regenerate the PDF from the submitted results, run `python tools/build_overview.py`.

Choose a pseudonymous profile alias and consent if you want memory or data processing. Different profiles keep separate preferences and observations. Recommendations with generic preferences remain available without consent.

Select study, sleep, away or learned routine mode. Enter current room conditions. Ask for a recommendation, inspect its controls and forecast, and optionally simulate the next 15 minutes. The actual local model interprets natural-language preferences, then the app shows its proposed changes for review. Confirm to save or discard and rephrase. Nothing is saved during preview. Unsupported or invalid extractions leave the profile unchanged.

For a quick demo, choose **Try the rain example**. The same room is simulated twice, with and without rain. The example uses default preferences and leaves your current room and profile settings alone. The one-hour forecast compares the suggested settings with the fixed schedule under the same room conditions. The two cards show final air temperature and fan electricity for that hour. Open **See the readings** for the 15-minute results.

Pilot & data can validate a CSV, calibrate its room parameters and apply them to the current profile. It also exports and erases that profile's stored records. Optional accept/decline votes stay separate from synthetic benchmark outcomes.

Study results displays the submitted study and links to its PDF and raw evidence. With the pinned local model running, **Run 7-day comparison** starts a new study and links to its report when the run finishes. Each dashboard run has its own folder under `build/study-runs/`. The most recent finished report is available after a restart.

## Reproduce the full project

```powershell
python -m hostel_cooling setup-model
python -m hostel_cooling study --days 7 --seeds 11 23 47
python -m unittest discover -s tests -v
python tools/verify_submission.py
```

**run-study.bat** also runs the complete study. Each CLI run defaults to a new folder under `build/` and prints the path at startup. You can supply an empty directory with `--output`. The new run includes its own trained models, pilot data, reports and evidence. Model inference is the main runtime cost. Matching requests can reuse explicitly labeled cached actual model responses. Controller latency is recorded separately from preference extraction. The response journal distinguishes generated results from cache hits.

The pipeline trains/saves models, generates a separate 14-day noisy pilot, calibrates the controller on chronological training data, compares nine methods over seven days and three weather seeds at a common hourly control cadence, evaluates 24 held-out language phrases, runs six predeclared energy weights, and produces the report.

To reproduce the frozen submitted results quickly without downloading the large transformer, use its recorded actual responses. Check out the submitted revision first, because later versions correct the comfort score:

```powershell
git checkout 85a8657
python -m hostel_cooling study --backend replay --output build/replay-study
python tools/verify_replay.py
```

Replay is explicitly labeled and refuses requests absent from the recorded journal. The verification writes its result in the replay folder. The separately executed replay reproduced trajectories and sensitivity files byte for byte, all nine methods' scientific metrics and every language outcome. Timings and backend labels are excluded from that equality check.

## Submission and evidence

**These files are kept as submitted, so they still show the old energy result.** The 35.1% fan saving in the report, slides, viva guide and overview came from [a fault that is now corrected](#corrected-the-fan-switched-off-in-extreme-heat). Do not quote it.

For the Desktop handoff, run `python tools/build_submission.py`, then `powershell -NoProfile -ExecutionPolicy Bypass -File tools/prepare_desktop.ps1`. The **Hostel Cooling AI - Professor Handoff** folder groups the report, overview, slides PDF and ZIP under **01 Submit to Professor**. **02 Take to Viva** holds the editable deck, viva guide and dashboard launcher. If the destination is already in use, the script creates a dated copy.

The final handoff includes a **14-page report**, **18-slide editable PowerPoint with native charts/tables and speaker notes**, a rendered slide PDF, and an **8-page viva guide with 34 questions and answers**. All four files are in outputs/study/. The application also links to the report, presentation and guide from Compare controllers.

To rebuild the editable presentation and viva guide:

```powershell
python -m pip install -r requirements-submission.txt
python tools/build_presentation.py
python tools/build_viva.py
```

Export the PPTX to PDF using PowerPoint or LibreOffice after changing slides. Then run python tools/build_submission.py to package the final deliverables, complete source and SHA256 manifest into ../Hostel_Cooling_Final_Submission.zip. The package excludes historical offline outputs and private runtime data.

The current final outputs are in **outputs/study/**. Earlier v1 offline results under outputs/demo are historical artifacts and are not the completed submission.

| Output | Content |
| --- | --- |
| Hostel_Cooling_Project_Report.pdf | Complete submission report |
| Hostel_Cooling_Final_Presentation.pptx | Editable final presentation with native charts/tables and speaker notes |
| Hostel_Cooling_Final_Presentation.pdf | Rendered final slides |
| Hostel_Cooling_Viva_Guide.pdf / VIVA_GUIDE.md | Thirty-four viva questions, answers, key results and run commands |
| report.html | Browser report with figures and evidence links |
| summary.json / comparison.csv | Aggregate results and study metadata |
| runs.csv / trajectories.csv | Per-seed outcomes and every closed-loop control interval |
| llm_inference.jsonl | Actual transformer prompts, responses, model hashes, usage and timings |
| conversation_evidence.json | Scripted preference changes and actual extraction results |
| language_evaluation.json | All 24 held-out phrase outcomes, including failures |
| calibration.json | Estimated room parameters and untouched chronological holdout error |
| paired_comparisons.csv | Matched-seed differences and exploratory intervals |
| sensitivity.csv | All six declared objective-weight conditions |
| submission_verification.json | Required-baseline, raw-energy and constraint checks |
| reproducibility_verification.json | Independent frozen-response reproduction checks |
| presentation_data.json / PRESENTATION_NOTES.md | Eighteen-slide presentation content and viva notes |
| hypothesis_assessment.json | Findings, evidence and limits for all eight original proposal hypotheses |
| preference_change_phases.csv | Matched per-seed outcomes before and after the preference update |

**models/** contains saved ANN weights, activity counts, training data, validation results and the training curve. **data/** contains the synthetic observation data, its known generator/noise metadata and the fixed language benchmark. The source proposals define the combined course scope; docs/METHODS.md maps each requirement to implementation.

## Course baselines

| Course | Baseline set |
| --- | --- |
| CE F417 | Expert rules, scoped adaptive reference, trained ANN, actual generic LLM, proposed preference + physics + GA |
| CE F423 | Fixed schedule, scoped adaptive reference, room physics only, actual generic LLM, proposed preference + physics + GA |

The survey ablation holds the initial profile fixed. The no-physics ablation retains language memory while omitting room lookahead. The generic LLM receives current measurements and feasible control values, without personal history or a numerical RC forecast. All methods share explicit safety/availability constraints and a common decision cadence.

## Interpretation

The frozen 24-phrase benchmark achieved 17/24 exact matches (70.8%) without user correction. Every failure is retained. Automated research uses the raw extraction endpoint to measure this behavior. The application adds explicit review and confirmation before committing an interpretation, because quote grounding alone did not prevent all mistaken inferences.

The study reports energy and comfort together, including unfavorable outcomes. Fan EPI means fan kWh divided by floor area during the simulated period; it is not annual whole-building EPI. GRIHA/LEED course context does not imply a rating implementation or certification. The adaptive reference has a documented awake/study eligibility scope and a fallback elsewhere.

The fitted RC model and ANN remain simplified synthetic models. Low prediction error does not prove accurate physical parameters. Comfort and acceptance derive from an assumed numerical occupant, so neither establishes human benefit. Routine and language evaluation measure software behavior on declared synthetic datasets. A measured human study would answer a different empirical question.

## Run the tests

```powershell
python -m unittest discover -s tests
python tools/verify_submission.py
```

Tests that need the C++ planner are skipped until you [build it](#c-planner). GitHub runs the tests on Windows and Linux for every push. It also runs the sanitizers, the fault simulator and a small load test.

## Optional modes and development

Use `--backend offline` for the demo and rule-parser tests. The default backend requires local inference. The dashboard and `experiment` also support `--backend ollama` with `OLLAMA_MODEL` set to a real installed model.

```powershell
python -m pip install -r requirements-dev.txt
python -m playwright install --only-shell chromium
python tests/browser_smoke.py
```

Run the browser check against a running dashboard. It creates and erases unique test aliases and writes screenshots to `build/browser-smoke/`. Set `COOLING_TEST_REQUIRE_LLM=1` to require live inference. GitHub CI runs the software and model checks on Windows and Linux and exercises the offline browser workflow on Linux. Large model resources are pinned by revision, release and SHA256.

## Optional city forecast

Open **Use a city forecast**, search for a city, choose a location and click **Plan 12 hours**. Search sends the query to Open-Meteo and planning sends coordinates. The first forecast hour fills outdoor inputs and local time. Forecast wind is for open ground at 10 m, so the room model uses half of it, capped at 15 m/s. The half is an assumed shelter factor, not a measured one. Each row shows suggested settings and simulated end-of-hour readings for the selected activity. **Plan for roommates** takes two to four people's preferred temperatures and hours instead, and shows how the room should feel to each of them. Indoor readings stay local. Run the plan again after edits.
