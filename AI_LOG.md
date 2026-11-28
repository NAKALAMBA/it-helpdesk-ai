# AI Log

Claude Code (an AI coding assistant) wrote most of this project: the code, the unit tests, the expected outcomes in `eval/scenarios.yaml`, and the first draft of this log. I directed it, tested it with my own queries, reviewed the expected outcomes, and corrected it where it was wrong or overstated things. Every entry below says whether it can be checked in the git history.

## Key prompts (my own words; "…" marks where I shortened)

1. After pasting the Zycus assignment email: "tell me which project is the best for me"
2. "build the ai engineering one"
3. "Run the assistant on these 12 queries that are NOT in scenarios.yaml and show outcome/category/priority/article/flags for each: … Rules: unknown or low-confidence issues must escalate to a ticket or ask one clarifying question, never guess an article; no secrets stored; empty input handled gracefully. Fix anything wrong, add these 12 to scenarios.yaml with expected results …"
4. "The app crashes on start: "ImportError: cannot import name 'llm_status' from 'helpdesk.llm'" at app.py line 16. … Fix it so both files agree …"
5. "Add a small status badge in the Streamlit sidebar showing: LLM provider, whether it's available, last error (if any), and a count of replies where llm_phrased was used this session. Do not display or log the API key."
6. "Task: verify whether the optional LLM layer actually works with the key provided on this laptop. If it can't be verified, document that honestly. …"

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

## What I decided / kept control of
- I asked for the 12 unseen-query tests and the rule that the assistant must escalate or ask, never guess an article.
- I told the assistant not to build an OpenAI or local-model adapter without my decision, and to document the untested LLM path honestly instead.
- I required that API keys and `.env` are never read, printed or committed.
- I had the AI attribution lines removed from all commit messages, keeping authors, dates and content unchanged.
- [TODO - confirm or delete: "I agree that the LLM must never decide outcome, priority or tickets, because …"]
- TODO (my own view on scenario #5, disabling the device-management agent): …
