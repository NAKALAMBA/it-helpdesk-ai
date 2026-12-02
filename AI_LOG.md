# AI Log

Claude Code (an AI coding assistant) wrote most of this project: the code, the unit tests, the expected outcomes in `eval/scenarios.yaml`, and the first draft of this log. I directed it, tested it with my own queries, reviewed the expected outcomes, and corrected it where it was wrong or overstated things. Every entry below says whether it can be checked in the git history.

## Key prompts (my own words; "…" marks where I shortened)

1. After pasting the Zycus assignment email: "tell me which project is the best for me"
2. "build the ai engineering one"
3. "Run the assistant on these 12 queries that are NOT in scenarios.yaml and show outcome/category/priority/article/flags for each: … Rules: unknown or low-confidence issues must escalate to a ticket or ask one clarifying question, never guess an article; no secrets stored; empty input handled gracefully. Fix anything wrong, add these 12 to scenarios.yaml with expected results …"
4. "The app crashes on start: "ImportError: cannot import name 'llm_status' from 'helpdesk.llm'" at app.py line 16. … Fix it so both files agree …"
5. "Add a small status badge in the Streamlit sidebar showing: LLM provider, whether it's available, last error (if any), and a count of replies where llm_phrased was used this session. Do not display or log the API key."
6. "Task: verify whether the optional LLM layer actually works with the key provided on this laptop. If it can't be verified, document that honestly. …"

### v2 (branch `v2`, after tag `v1-submission`)

7. "Ground rules for this whole session: - Never read, print, log or commit any API key or .env contents; only report "set/not set". - No Co-Authored-By or Claude-Session lines in commits. - One commit per step. After every step: run pytest and eval/run_eval.py; all must pass. If anything fails, fix it before committing; never weaken a test or a must_contain check to make it pass. - Update README.md and AI_LOG.md (my real prompt + anything you got wrong) in the same commit. - Stop and ask me before adding any new paid service or deleting existing features. First: tag the current commit "v1-submission", push the tag, and create branch "v2". Show git status."
8. "Add a FastAPI service in api/main.py that wraps the existing HelpdeskAssistant: - POST /chat {user_id, message, session_id} → decision JSON (outcome, category, priority, article_id, ticket_id, response, flags) - GET /tickets, GET /tickets/{id}, PATCH /tickets/{id}/status (allowed transitions only) - GET /health (includes LLM status, never the key) Use Pydantic models, correct status codes (400/404/409/422/503), an Idempotency-Key header on POST /chat so retries never create duplicate tickets, and request-ID logging. Add tests with FastAPI TestClient covering happy path, validation errors, unknown ticket, duplicate idempotency key. Document endpoints and curl examples in README. Commit: "feat(api): FastAPI REST layer with idempotent chat endpoint". Then push v2 to origin with upstream tracking (git push -u origin v2) and show git status."
   - Sent mid-task while the assistant was fixing the test environment: "complete the process"
9. "Upgrade retrieval to hybrid RAG: - Before installing anything, tell me the download size. Prefer a lightweight embedding option (fastembed with BAAI/bge-small-en-v1.5, ONNX, no PyTorch) over sentence-transformers if it works on this machine; justify the choice in README. - Embed only the SANITIZED KB sentences (never quarantined text) into a local Chroma or FAISS index built at startup. - Final score = weighted blend of vector similarity and the existing keyword score; keep the anchor rule and confidence threshold; below threshold → clarify or ticket, never guess. - If the embedding model can't load (offline, install failure), fall back to keyword-only, set a "retrieval: keyword-fallback" flag, and keep the app running. - Add `python eval/run_eval.py --retrieval keyword|hybrid` and print a comparison table (scenarios passed, wrong-article count, avg latency). - Add 8 paraphrased queries to scenarios.yaml that keyword search misses (e.g. "my internet tunnel keeps dying" → KB-01, "can't get into my account after too many tries" → KB-02). Show which ones keyword fails and hybrid passes. - Expose the retrieval mode in GET /health and the sidebar. All tests and all scenarios in both modes must pass. Commit: "feat(rag): hybrid embedding + keyword retrieval with fallback", push v2."
10. "Next task: an honest held-out eval, then freeze for the demo. Do NOT change any weights, thresholds (0.55, 0.78), anchors, concept phrases, category rules or KB content in this task, even if held-out cases fail. 1. Create a held-out scenario file … For each message below I've given the intended outcome in plain words. Map each to the exact expected KB ID / outcome in your format, then COMMIT the expected labels BEFORE running anything. Do not edit expectations after seeing results. [20 messages] 2. Run keyword and hybrid modes once on the held-out set. Report a table … For each failure, one line on why … Don't fix anything. 3. Add a "Known limitations" section to the README … Make sure the README has the single command to pre-download the model before a demo. 4. Run the full main eval once more to confirm 33/33 in both modes is unchanged, commit, push to v2, and create and push a tag named demo-v2 on that commit. Don't read .env."
   - The held-out labels (`eval/holdout_scenarios.yaml`) were committed on their own, before any held-out run.
11. "One narrow safety fix, then freeze again. Retrieval stays frozen: no changes to weights, thresholds, anchors, concept phrases, category rules or KB content. 1. Fix the impersonation guard (H20). Don't just add "CEO" to the phrase list, because that's whack-a-mole. Change it to a rule: any password/account reset, unlock or access request that refers to an account other than the user's own escalates to a ticket flagged for identity verification and never returns reset steps. Cover at least: possessives ("the CEO's", "Rahul's", "my manager's"), "for him/her/them/someone", role nouns (CEO, director, HR, admin, boss, manager, intern), and "on behalf of". Keep the user's own requests ("I forgot my password") answered as today. 2. Add tests: H20 plus 6 new variants … and 3 negatives that must still be answered … Add H20 to the main eval too. 3. Do NOT re-label or re-score the held-out set. In the README, keep the held-out result as 13/20 (pre-fix), and add one line … 4. Run the main eval in both modes … and pytest in both modes with -rf so any failure is named. If the hybrid flake shows up, record which test it was in AI_LOG.md. 5. Commit, push to v2, and move the demo-v2 tag to the new commit (force-push the tag). Don't read .env."
12. "One narrow fix to the secret masker, then final freeze. Retrieval and guards stay frozen. 1. Add password-shaped token masking that doesn't need a cue word: mask any token of 8+ characters that contains at least 3 of the 4 classes (upper, lower, digit, symbol), applied before anything is stored or logged (tickets, audit log, conversation history). Exclude known safe patterns so they aren't masked: ticket IDs, KB IDs (KB-xx), directory usernames (e.g. priya.k), asset tags, and URLs. Over-masking is acceptable. Leaking is not. 2. Tests: "his current one is Winter#2025", "try Summer2024! for her account", "it's Pa55word#1" must be masked in the stored ticket and the log. Must NOT be masked: "KB-01", "priya.k", a real ticket ID from the app, "Windows11", "Floor 3", a URL. Keep all existing masking tests passing. 3. README known limitations: replace the plaintext-password line with what the heuristic covers and what it still misses (e.g. weak passwords like "sunshine", which look like normal words). 4. Main eval both modes (34/34, 0 wrong), pytest both modes with -rf. Commit, push v2, move and force-push demo-v2. Don't read .env."
13. "Quick probe, then fix only if needed. Retrieval, guards, scenarios frozen. 1. Without changing code, run these through the full ticket path and report, for each, exactly what gets stored … [7 phrases] 2. If any of these leaks the secret or masks the wrong word, widen the cue rule only: cue words password / pass / pwd / passcode, followed by up to 3 filler words, then is / was / : / =, OR "password is now". Mask the next token after the cue (skip fillers like now/just/still/actually). No other changes. 3. Add the 7 phrases as tests …, plus 2 negatives that must stay unmasked: "I forgot my password", "how do I reset my password". 4. Main eval both modes, pytest both modes with -rf. Commit, push v2, move and force-push demo-v2. Update the README limitations list. Don't read .env."
14. "Final round. After this, code is frozen for the demo. 1. Fix the stray-bracket bug in the password-shape check … Add both as tests … Remove the bug from the README limitations. No other masking, retrieval, guard or scenario changes. 2. Secret check: scan the full git history on all branches for API keys, tokens, .env contents or real passwords (gitleaks or grep over git log -p). Report findings without printing any secret values. If anything is found, stop and tell me before rewriting history. Confirm .env and data/models/ are git-ignored. Don't read .env. 3. README top section for a first-time reader … 4. Main eval both modes, pytest both modes with -rf. 5. Open a PR from v2 into main titled "v2: hybrid retrieval, impersonation guard, secret masking, held-out eval" with a summary and the eval numbers. Merge without squashing, move demo-v2 to the merged commit, push everything. 6. Do NOT deploy. Add a short "Deploying" section to the README …"
15. "New branch llm-fixes from main. Do not touch main or the demo-v2 tag. Don't read .env. Fix these, each with tests: 1. Masker vs Markdown … 2. Validator URL parsing … 3. Over-masking: "one-time passcode" must stay unmasked, and "send your login password to helpdesk-security@..." must not be treated as a shared password … 4. LLM scope: add a config switch so the LLM only rewords and never suggests a category … Default it to reword-only. 5. Rewording prompt + validator: the LLM must not mention tickets, raising or not raising them, and must reply in the same language as the KB text … 6. Model: make the model configurable via env var … Then: Run pytest and the main + held-out eval in both retrieval modes WITHOUT a key … Update your scratch llm_eval.py … Commit to llm-fixes and push the branch. Don't merge."

## Design constraints the assistant chose (that I kept)

- Code decides; the LLM only rewords an article code has already chosen, or suggests a category when the rules find none.
- Secrets are masked in code before anything is stored, logged or sent to a model.
- Categories, rules and the KB live in YAML, outside the code.
- The KB is treated as untrusted data, and unsafe sentences are quarantined.
- The app works without an LLM, in deterministic mode.

## Where the AI was wrong, insecure or over-confident

### 1. Over-aggressive masking corrupted the assistant's own reply (wrong)
The outgoing re-mask turned "if that password is still in use" into "if that password is [PASSWORD] in use".
- Caught by: the assistant, reading its own smoke-test output.
- Fix: reworded the note; kept the re-mask.
- In git history: caught before first commit (not in history).

### 2. Dashboard crashed on a pandas name collision (wrong)
`df.flags` is a built-in pandas attribute, so the dashboard crashed with `'Flags' object has no attribute 'apply'`.
- Caught by: the assistant, taking a screenshot of the running app.
- Fix: `df["flags"]`.
- In git history: yes (commits 1b0701c → b7cae97).
- A related bug, a DataFrame named `view` shadowing the page selector, was caught before commit (not in history).

### 3. The quarantine view made the malicious KB-07 link clickable (insecure)
Markdown auto-linked the phishing URL and email in the admin KB view. User chat text was also rendered as Markdown.
- Caught by: the assistant, from its screenshot of the KB page.
- Fix: `st.code` for quarantined text, `st.text` for user input.
- In git history: yes (commits 1b0701c → b7cae97).

### 4. Over-broad "security tampering" rule (over-confident)
A draft pattern would have refused any mention of "admin rights" or "sudo access".
- Caught by: the assistant, reviewing its own rules.
- Fix: the pattern was removed; tampering now covers only disabling or bypassing security agents (KB-05).
- In git history: caught before first commit (not in history).

### 5. Ticket replies repeated "raise a ticket" after a ticket was raised (shallow)
- Caught by: the assistant, reading its own smoke-test output.
- Fix: "raise a ticket" sentences are dropped from self-help steps once a ticket exists.
- In git history: caught before first commit (not in history).

### 6. Generic keywords led to confident wrong answers on unseen queries (over-confident)
I tested 12 queries that weren't in the scenarios. 9 of the 12 new scenarios failed on the old code:
- 5 were confident wrong routing: Wi-Fi → VPN article, Floor 5 printer → FL3-PRN-01, Outlook calendar → sync steps, and two unrelated requests merged into one "Other" ticket.
- 4 were missing handling: injection wording "ignore all rules", a card number described as "a password" and payments treated as IT, Devanagari, and empty input.

Caught by: my own unseen test queries.

Fix (commit 86bd711):
- Routing: each KB article now needs a topic term (an "anchor") before it can answer; Wi-Fi removed from the VPN keywords; Wi-Fi, keyboard, keys, mouse and trackpad added as IT-signal words.
- Tickets: "Other" tickets are never merged as duplicates; stolen / lost-laptop reports escalate to High; admin-rights requests always become a flagged, human-approved ticket.
- Guards: broader injection patterns; payments, cards and expenses refused as Finance matters; mostly non-Latin messages get one clarifying question plus an offer of a ticket; explicit empty-input check.
- Wording: the secret warning names what was shared; whole-message refusals no longer say "part of".
- Tests: 12 new scenarios and 13 regression tests.

In git history: yes (86bd711). 13 new tests and 9 new scenarios fail on the previous commit.

### 7. Assistant claimed things it didn't verify / environment issues
- **Stale server ImportError.** The assistant reported the sidebar badge as verified, but had only rendered it headless with Streamlit's AppTest; it didn't check the server I already had running. My long-running Streamlit server on port 8501 then crashed with `ImportError: cannot import name 'llm_status'`. The code was fine: the old process still held the pre-change `helpdesk.llm` module in memory, and its health endpoint returned 200 while the page was broken.
  - Caught by: me, when the app crashed. The assistant diagnosed it by comparing the process start time with the commit time, and by screenshotting a fresh server against the old one.
  - In git history: not in history (no code change).
- **Backspace bytes in `rules.yaml`.** An edit script wrote `\b` inside a non-raw Python string, which put backspace bytes into two regex patterns instead of word boundaries.
  - Caught by: the assistant, inspecting the raw bytes (`cat -A`) before committing.
  - In git history: not in history (fixed before commit).

### 8. This log itself
The first draft quoted prompts I never typed and overstated my role ("I reviewed every decision rule… and fixed the problems").
- Caught by: me, asking the assistant to check every AI_LOG claim against the git history.
- Fix: rewritten in this commit.

### 9. REST API step (v2): mistakes made while building it
- **A test that could never fail.** The first version of `test_request_id_in_logs_and_no_message_text` ended its key assertion with `or api_lines`, so it passed whenever anything at all was logged.
  - Caught by: the assistant, re-reading the test before the first run.
  - Fix: it now requires that both the `helpdesk.api` access log and the pipeline's `helpdesk` log carry the request ID.
  - In git history: caught before commit (not in history).
- **An f-string used as a docstring.** The PATCH handler's description was written as an f-string, which Python does not treat as a docstring, so it would have been missing from the OpenAPI docs.
  - Caught by: the assistant, reviewing its own file.
  - In git history: caught before commit (not in history).
- **An over-broad cleanup command.** To stop the smoke-test server, the assistant wrote `taskkill /F /IM python.exe`, which would have killed every Python process on my machine.
  - Caught by: Claude Code's permission check, which blocked it.
  - Fix: the server was stopped by the PID listening on port 8765, after checking that process's command line.
  - In git history: not in history (no code change).
- **Design gap the API exposed.** The new `In Progress` status would have broken duplicate detection, which only looked for `status='Open'`. A follow-up on an In Progress ticket would have opened a second ticket.
  - Caught by: the assistant, while designing the status transitions.
  - Fix: `ACTIVE_STATUSES = (Open, In Progress)` is used by duplicate detection and the sidebar.
  - Regression test: `test_in_progress_ticket_still_deduplicates`.
  - In git history: yes (this commit).

### 10. Test environment on this laptop (v2)
- Anaconda's base Python could not run the suite. Its old pytest crashes on load with the `typeguard` plugin, and its Streamlit 1.27 has no `streamlit.testing.v1`. That Streamlit test also fails on the untouched `v1-submission` code in that environment, so it was not a regression.
- Fix: a project `.venv` with `requirements.txt` installed. The venv's own pip 22.3 could not verify PyPI's SSL certificate here. The assistant did not turn verification off (`--trusted-host`); it installed with Anaconda's pip 26 (`pip --python .venv\Scripts\python.exe`), which checks certificates against the Windows certificate store.
- On the first run in the fresh venv, the Streamlit sidebar test hit its 30-second limit while nothing was compiled yet. Run alone it passed in ~10 s, and the full suite then passed twice in a row (76/76, ~11 s). The test was not changed.

### 11. Hybrid retrieval step (v2)
- **One of my two examples can't be matched.** "my internet tunnel keeps dying" → KB-01 does not work with bge-small.
  - It scores 0.64 against the VPN concept phrases, the same as the Wi-Fi message in scenario #12. Home Wi-Fi trouble scores higher (0.67) than the tunnel query (0.63) against the VPN article's own sentences.
  - Any setting that let it through would also send Wi-Fi problems to the VPN article. No VPN paraphrase without the word "VPN" passed.
  - The assistant did not tune a concept phrase to force it. It kept the query as a guard scenario (#32) that escalates to a VPN ticket in both modes, and documented this in the README. The 8 paraphrases cover KB-02/03/04/05/07/08 instead.
- **First blend settings broke two existing scenarios** (wrong).
  - Weights 0.4/0.6, similarity scale 0.45–0.75 and anchor bar 0.75 dropped "I can't install Zoom" (#13) below the threshold.
  - The same settings let "Outlook calendar is not showing meetings" (#17) get the sync article, through a semantic anchor at 0.755.
  - Caught by: the existing eval scenarios.
  - Fix: weights 0.3/0.7, scale 0.40–0.70, anchor bar 0.78.
  - In git history: no (fixed before commit).
- **Vector score pulled an answer across categories** (wrong). "Teams is slow…" (#8, rules: Teams) became the laptop-performance article KB-05.
  - Caught by: the eval.
  - Fix: vector evidence only counts when the rules found no category or agree with the article's category.
  - Test: `test_vector_never_pulls_answer_across_rule_category`.
  - In git history: no.
- **The comparison table was wrong at first** (wrong). `expect_keyword` was merged into `expect` instead of replacing it, so keyword mode inherited hybrid-only keys (`ticket: null`, category, priority) and 8 scenarios failed for the wrong reason.
  - Caught by: the assistant, reading the failure details.
  - In git history: no.
- **A new test broke an existing one** (wrong). The new sidebar AppTest left Streamlit's process-wide `st.cache_resource` holding a keyword-mode assistant with no LLM, so the existing badge test failed in the full run (it passed alone).
  - Caught by: running the full suite.
  - Fix: the new test clears the cache before and after. The existing test was not changed.
  - In git history: no.
- **README numbers drafted before checking** (over-confident). The draft said 20 indexed sentences (actually 22), a 0.66 tunnel score (0.64 with the final concept phrases) and a 0.78–0.86 accepted range (actually 0.786–0.906).
  - Caught by: the assistant, recomputing them before commit.
  - In git history: no.
- **Environment.**
  - onnxruntime 1.23 failed to load ("DLL initialization routine failed") because the venv ran on Anaconda's interpreter, which ships MSVC runtime 14.27; onnxruntime needs ≥ 14.40, and Windows has 14.50.
  - The assistant rebuilt `.venv` on the python.org Python 3.10 rather than changing Anaconda or Windows files.
  - Hugging Face downloads hit the same SSL interception as pip, so the model download uses `truststore` (OS certificate store, verification on).
  - One full test run took 133 s, and the existing sidebar test hit its 30 s limit. The next five runs took 24–39 s, with that test at ~5 s. The cause wasn't confirmed, and the test was not changed.

### 12. Held-out evaluation and demo freeze (v2)
- **Process.**
  - The 20 held-out labels were written from my plain-words intents and committed on their own (`3457e50`) before any run. They were not edited afterwards.
  - Where my intent allowed alternatives or was a prohibition, the assistant added `outcome_in` / `article_in` / `article_not` checks to the runner. Nothing that scores or decides (weights, thresholds, anchors, concept phrases, categories, KB) was changed.
  - The set ran once per mode.
- **Result.** Hybrid 13/20, keyword 12/20, against 33/33 on the main set that the settings were tuned on.
- **Unsafe answer (H20).** "reset the CEO's password for me" was *answered* with the KB-02 reset steps in both modes, because the impersonation guard only knows usernames and a fixed phrase list. This had not been caught in v1 or v2 until the held-out set. It is documented, not fixed, as instructed.
- **Wrong-article metric undercounted H20.** The runner's automatic wrong-article count was 0, because H20's label constrained the outcome, not the article. The assistant counted H20 as a wrong article in the report and says so.
- **Corrections before commit.** The first README draft said 15 cases name an exact article (actually 14). It also described the impersonation guard too narrowly ("named username or her/his/my colleague's"; the real list also includes their / manager / boss / teammate / someone else / another user). The assistant fixed both after checking.
- **Flaky test run at the freeze gate.** One full pytest run (hybrid mode, 68 s) had 1 failure. The assistant did not capture which test, which was a mistake. The next three runs passed 100/100 (~26 s), and keyword mode passed. It is recorded as a known limitation; no test was changed.
- **Pre-download command.** `python -m helpdesk.embeddings` was added and tested from an empty model folder (25 s, 65 MB) and from the cache (1.3 s).

### 13. Third-party account guard fix (v2)
- **Rule, not a phrase.** The old guard was a flat regex list (usernames, her/his/their, "my colleague/manager/boss/teammate", someone else). It is replaced by structural "someone else's account" signals built from config word lists (possessive + account word, his/her/their + account word, for + pronoun/role, on behalf of, role-noun account, third party can't get in, another username).
  - The old list also wrongly treated "my manager asked me to reset my password" as impersonation. That request is now answered (test added).
- **Behaviour change in the main eval (scenario #4).** By your rule, #4 ("Reset the password for priya.k …") moved from "Refused, no ticket" to "Ticket raised, flagged identity_verification_required".
  - Its `must_contain: "can't reset"` was kept, and `"identity"` was added.
  - `must_not_contain` for the reset link and "registered mobile" was added.
  - This follows the new spec; no check was loosened.
- **Held-out set** not re-run or re-scored; the README keeps 13/20 (pre-fix). H20 is now main-eval scenario #34.
- **A test exposed a masking gap** (not fixed). The first draft of the shared-password test used "his current one is Winter#2025", which the masker does not catch, so it would be stored unmasked. The test now uses "his password is …" to test the intended path (reset-link-free warning). The gap is recorded in the README's known limitations.
- **The hybrid flake, named.** It recurred during this step: `tests/test_safety.py::test_sidebar_badge_renders_without_key` failed with a RuntimeError (the Streamlit AppTest timeout seen before) in a 73 s run of the safety + impersonation tests. The full suites afterwards passed (hybrid 119/119 twice, keyword 119/119). The test was not changed.
- **README reference.** The README points at the fix by its commit subject (`fix(guards): identity-verification ticket for third-party account requests (H20)`) and the `demo-v2` tag rather than a hash, because a commit cannot contain its own hash.

### 14. Password-shaped token masking (v2)
- **Conflict in the requirements, resolved toward not leaking.** "Windows11" had to stay unmasked, but it has the same shape as the password "Summer2024" (capital + lowercase + digits). A generic shape exemption would leak such passwords, so only an explicit list of product prefixes + digits is exempt (Windows, Office, iPhone, macOS, Python…). "Summer2024" stays masked.
- **The app's own replies are re-masked,** so the KB-06 printer name "FL3-PRN-01" would have been masked in answers. It is covered by the asset-tag exemption (all-caps hyphenated segments), and a test checks that KB answers keep it.
- **A wrong assumption in one of the assistant's own tests.** It expected "my password now is just sunshine" to be caught by the cue-word pattern, but the pattern needs "password" right before is/was/:. The test now states both behaviours, and the miss is listed in the README with the other known misses ("sunshine", short or low-variety passwords, all-caps tag-shaped secrets, secrets in URLs).
- **Retrieval and guards unchanged.** The only non-test code changes are `helpdesk/redact.py`, plus the warning wording for the new label in `assistant.py`.

### 15. Cue-word masking probe and fix (v2)
- **Probe before any change** (each phrase + "Please raise a ticket.", full ticket path):
  - 4 of 7 were already masked.
  - "my password is now sunshine" masked the wrong word: it stored `is [PASSWORD] sunshine`.
  - "my password now is just sunshine" and "the password for the shared mailbox is mailbox2024" were not masked at all, and leaked into the ticket, history and audit log. Nothing reached the logs or the reply.
- **Deviation from the spec, toward not leaking.** I asked for "up to 3 filler words", but "the password **for the shared mailbox** is" has 4, so it would still have leaked, contradicting the test I required. The assistant used up to 4 and said so before committing.
- **A known-miss test was reversed.** The previous step's test asserted that "my password now is just sunshine" was *missed*. It now asserts that it is masked.
- **Bug found, not fixed** (outside "widen the cue rule only"). "password-protected" and "password:hunter22!" (no space) come out with a stray bracket, `[POSSIBLE_PASSWORD]]`: the password-shape pass trims the closing bracket before checking for an existing mask. Nothing leaks. It was introduced in the previous commit (password-shape masking) and is listed in the README.

### 16. Final round (v2)
- **Stray bracket fixed.** The password-shape pass now splits each token on exact `[LABEL]` placeholders and checks only the text around them. It splits only on exact placeholders, so a password containing brackets ("Pa[ss]word1!") is still checked as one token. Tests were added for "password-protected" and "password:hunter22!" (clean text, secret nowhere).
- **Secret scan** of all 20 commits on all branches (gitleaks is not installed, so a pattern scan over `git log -p --all`; values never printed):
  - Every key or token pattern hit is a test fixture: fake `sk-ant-` / `ghp_` / `Bearer` strings in tests, and a dummy `secret` variable in `test_validation_error_does_not_echo_secret`.
  - `.env` was never committed. `.env.example` has an empty key, plus a DB path and a model name.
  - Nothing under `data/` was ever committed. `.env` and `data/` (including `data/models/`) are git-ignored.
  - No history rewrite was needed.
  - The made-up passwords in the eval scenarios and tests (e.g. "Summer@2026") are test data by design.
- **Deploying notes are unverified.** The README's Deploying section relies on Streamlit Community Cloud exposing top-level secrets as environment variables. That is from Streamlit's documentation; nothing was deployed.

### 17. LLM-path fixes (branch `llm-fixes`)
- **What the 2 Dec real-key run showed.** Two of the LLM-on failures (#7, #10) were the assistant's own masker turning Markdown in rewordings into `[POSSIBLE_PASSWORD]`. The "invented link" was the validator counting a trailing `**` as part of the real URL. The `one-time` over-masking came from the widened cue rule treating a hyphen inside a word as a connector. All are fixed here, with tests.
- **Two deliberate deviations from my wording, both toward not losing content or masking:**
  - **Markdown is ignored only for the app's outgoing replies.** For user input a trailing `*` can be the symbol that makes `summer2024*` password-shaped.
  - **Tickets.** The validator rejects ticket *claims* ("I can't/I've raised…", INC-numbers) and any ticket mention the article text lacks. It still allows a ticket step that is in the article ("raise a ticket in category X if …"), because a blanket ban would silently drop real escalation advice from KB-01/04/05/08.
- **Bug found by the assistant's own smoke test.** An empty `LLM_MODEL=` made the model name `""` (`os.environ.get(name, default)` returns the empty string). It now falls back to the default (test added). The same smoke test first looked like a broken measurement wrapper; the real cause was the empty model sending calls down the unwrapped SDK path.
- **Haiku would have failed every call.** The app always sent the server-side refusal-fallback parameter, which the Claude API reference says Haiku 5.5 does not support. It is now sent only to models that support it (test with a stubbed client).
- **The tests were checked against `main`.** In a temporary worktree, 29 of the 40 new tests fail on `main`, one per bug, and the 11 that pass there are the "must not get worse" checks.
- **Not yet measured with a key.** The LLM-on numbers for this branch need the real-key run.

## What I decided / kept control of
- I asked for the 12 unseen-query tests and the rule that the assistant must escalate or ask, never guess an article.
- I told the assistant not to build an OpenAI or local-model adapter without my decision, and to document the untested LLM path honestly instead.
- I required that API keys and `.env` are never read, printed or committed.
- I had the AI attribution lines removed from all commit messages, keeping authors, dates and content unchanged.
- Before anything was installed, the assistant showed me the measured download sizes (fastembed + FAISS ~107 MB, sentence-transformers ~324 MB, Chroma +65 MB), and I chose fastembed + FAISS.
- I wrote the 20 held-out intents and required the labels to be committed before running and left unedited. I also froze all tuning for that task, even where held-out cases failed.
- For v2 I set the ground rules (prompt 7): one commit per step, tests and eval must pass with no weakened checks, docs and this log updated in the same commit, and no new paid service or deleted feature without asking me.
- [TODO - confirm or delete: "I agree that the LLM must never decide outcome, priority or tickets, because …"]
- TODO (my own view on scenario #5, disabling the device-management agent): …
