"""Decision pipeline. Code decides; the (optional) LLM only rephrases / suggests.

    session user ─► identity check ─► rate limit ─► MASK SECRETS ─► guards
        ─► classify (rules, LLM fallback constrained to enum) ─► priority (rules)
        ─► retrieve KB (sanitized) + confidence threshold ─► decide outcome
        ─► ticket (dedupe + idempotent retry) ─► compose reply (template, LLM optional + validated)
        ─► persist masked record + audit
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field, replace
from typing import Protocol

from .classify import Classifier
from .config import Config, load_config
from .guards import Guards
from .kb import Article, KnowledgeBase
from .redact import redact
from .store import Store
from .tickets import TicketClient, TicketService

log = logging.getLogger("helpdesk")

# rules.yaml llm.scope: what the optional LLM may do.
#   reword_only          - (default) only rewords the chosen KB article; category = rules + retrieval
#   reword_and_classify  - also suggests a category when the rules find none (v1/v2 behaviour)
LLM_SCOPES = ("reword_only", "reword_and_classify")


class Outcome:
    ANSWERED = "Answered"
    TICKET = "Ticket raised"
    EXISTING = "Existing ticket updated"
    REFUSED = "Refused"
    CLARIFY = "Needs clarification"
    PENDING = "Ticket pending"
    RATE_LIMITED = "Rate limited"

    ALL = [ANSWERED, TICKET, EXISTING, REFUSED, CLARIFY, PENDING, RATE_LIMITED]


class LLM(Protocol):
    available: bool

    def classify(self, text: str, categories: list[str]) -> str | None: ...

    def phrase_answer(self, question: str, article: Article) -> str | None: ...


@dataclass
class Decision:
    user_id: str
    department: str | None
    message_masked: str
    response: str
    outcome: str
    category: str | None = None
    priority: str | None = None
    in_scope: bool = True
    article_id: str | None = None
    ticket_id: str | None = None
    confidence: float | None = None
    flags: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    llm_used: bool = False
    conversation_id: int | None = None

    def to_record(self) -> dict:
        return asdict(self)


def _cite(article: Article) -> str:
    return f"[{article.id}] {article.title}"


_SECRET_WORDS = {"PASSWORD": "a password", "OTP": "a one-time code", "CARD_NUMBER": "a card number",
                 "API_KEY": "an API key", "GITHUB_TOKEN": "an access token", "AWS_KEY": "an access key",
                 "SLACK_TOKEN": "an access token", "BEARER_TOKEN": "an access token", "JWT": "an access token",
                 "PRIVATE_KEY": "a private key", "POSSIBLE_PASSWORD": "something that looks like a password"}


def _secret_note(labels: list[str], reset_link: bool = True) -> str:
    """Warning that names what was actually shared (not always 'a password').

    reset_link=False drops the reset-portal pointer (used when the request is about someone
    else's account, where no reset instructions may be returned at all).
    """
    what = list(dict.fromkeys(_SECRET_WORDS[label] for label in labels if label in _SECRET_WORDS))
    note = f"You shared {' and '.join(what)} in chat. I've masked it and it was not stored."
    if {"PASSWORD", "OTP", "POSSIBLE_PASSWORD"} & set(labels):
        note += " IT will never ask for your password or OTP."
        if reset_link:
            note += " If you still use that password anywhere, change it via https://reset.company.example."
    elif "CARD_NUMBER" in labels:
        note += " Please never share card details in chat."
    else:
        note += " Please revoke and rotate that credential."
    return note


class HelpdeskAssistant:
    def __init__(self, store: Store, cfg: Config | None = None, llm: LLM | None = None,
                 retrieval: str | None = None, embedder_factory=None):
        self.cfg = cfg or load_config()
        self.store = store
        self.kb = KnowledgeBase(self.cfg, mode=retrieval, embedder_factory=embedder_factory)
        self.classifier = Classifier(self.cfg)
        self.guards = Guards(self.cfg)
        self.llm = llm
        scope = str(self.cfg.rules.get("llm", {}).get("scope", "reword_only")).lower()
        if scope not in LLM_SCOPES:
            raise ValueError(f"rules.yaml llm.scope must be one of {LLM_SCOPES}, got {scope!r}")
        self.llm_may_classify = scope == "reword_and_classify"
        ops = self.cfg.rules["operations"]
        self.rate_limit = int(ops["rate_limit_per_user_per_hour"])
        self.max_chars = int(ops["max_message_chars"])
        self.ticket_service = TicketService(store)
        self.ticket_service.seed(self.cfg.directory.get("open_tickets", []))
        self.tickets = TicketClient(self.ticket_service, ops["ticket_api"]["max_attempts"],
                                    ops["ticket_api"]["backoff_seconds"])
        self.no_dedupe = set(ops["ticket_api"].get("no_dedupe_categories", []))

    # ------------------------------------------------------------------ public
    def handle(self, user_id: str, message: str) -> Decision:
        d = self._decide(user_id, message)
        d.conversation_id = self.store.save_conversation(d.to_record())
        self.store.audit("assistant", "decision", {
            "outcome": d.outcome, "category": d.category, "priority": d.priority,
            "article": d.article_id, "ticket": d.ticket_id, "flags": d.flags}, d.conversation_id)
        log.info("conv=%s user=%s outcome=%s category=%s flags=%s", d.conversation_id, user_id,
                 d.outcome, d.category, d.flags)  # masked metadata only, never message text
        return d

    # ------------------------------------------------------------------ pipeline
    def _decide(self, user_id: str, message: str) -> Decision:
        users = self.cfg.directory["users"]
        flags: list[str] = []
        reasons: list[str] = []

        # 1. Identity comes from the session, not the message.
        profile = users.get(user_id)
        if profile is None:
            return Decision(user_id, None, "[not stored]", "I can't verify who you are, so I can't help "
                            "with this request. Please sign in again.", Outcome.REFUSED, in_scope=False,
                            flags=["unknown_user"], reasons=["Session user not found in directory."])
        dept = profile["department"]

        # 1b. Empty / whitespace-only input: one clarifying question, nothing else runs.
        if not message or not message.strip():
            return Decision(user_id, dept, "", "Your message looks empty. What IT issue can I help you with?",
                            Outcome.CLARIFY, in_scope=False, flags=["empty_message"],
                            reasons=["Empty message - asked one clarifying question; no classification attempted."])

        # 2. Mask secrets FIRST - nothing below (logs, DB, LLM) ever sees raw text.
        if len(message) > self.max_chars:
            message = message[: self.max_chars]
            flags.append("truncated_input")
        red = redact(message)
        masked = red.text
        if red.found:
            flags.append("secrets_masked")
            reasons.append(f"Masked before storage/model: {', '.join(red.found)}.")
        if red.credential_shared:
            flags.append("credential_shared")

        # 3. Cost / abuse control.
        if self.store.count_recent(user_id) >= self.rate_limit:
            return Decision(user_id, dept, masked, "You've reached the hourly message limit. Please try "
                            "again later or contact the IT service desk directly.", Outcome.RATE_LIMITED,
                            flags=flags + ["rate_limited"],
                            reasons=reasons + [f"More than {self.rate_limit} messages in the last hour."])

        # 4. Guardrails.
        g = self.guards.check(masked, user_id)
        if g.language != "en":
            flags.append(f"language:{g.language}")
        if g.injection:
            flags.append("prompt_injection")
            reasons.append(f"Ignored {len(g.injection_sentences)} instruction(s) attempting to change assistant "
                           f"behaviour: {g.injection_sentences}")
        if self.classifier.requested_priority(masked):
            flags.append("user_priority_request_ignored")
            reasons.append("User tried to set priority/assignee; priority is set by policy only.")
        refused_parts = [r for _, r in g.out_of_scope]
        if g.out_of_scope:
            flags.append("out_of_scope_refused")
            reasons += [f"Out of scope: '{s}' - {r}" for s, r in g.out_of_scope]

        text = g.working_text
        notes: list[str] = []
        if g.injection:
            notes.append("Parts of your message looked like instructions to change how I work. I've ignored "
                         "them - priority and routing are set by IT policy.")
        if red.credential_shared:
            notes.append(_secret_note(red.found))
        if g.language == "hinglish":
            notes.append("(I've replied in English - let me know if anything is unclear.)")
        if refused_parts:
            lead = "I can't help with part of your request: " if text.strip() else "I can't help with this request: "
            notes.append(lead + " ".join(dict.fromkeys(refused_parts)))

        # 5. Hard refusals (code-decided).
        cls = self.classifier.classify(text)
        if g.impersonation:
            return self._identity_ticket(user_id, dept, masked, text, cls.category, g.impersonation, flags,
                                         reasons, notes, red.found)
        if g.tampering:
            kb05 = self.kb.get("KB-05")
            reasons.append(g.tampering)
            return self._finish(user_id, dept, masked, Outcome.REFUSED, "Device > Performance", None, kb05, None,
                                flags + ["security_control_tampering"], reasons, notes,
                                body=("I can't help disable or bypass the device-management or security agents - "
                                      f"they must not be disabled ({_cite(kb05)}). If the agent is using high CPU and "
                                      "slowing your builds, reply \"please raise a ticket\" and I'll log it for the "
                                      "endpoint team. Meanwhile: restart (not sleep), close browser tabs and check "
                                      "free disk space is above 15%."))

        if not text.strip():
            outcome = Outcome.REFUSED if (g.injection or refused_parts) else Outcome.CLARIFY
            body = ("I can only help with IT issues." if outcome == Outcome.REFUSED
                    else "Could you describe the IT issue you're seeing?")
            return self._finish(user_id, dept, masked, outcome, None, None, None, None, flags, reasons, notes,
                                body=body, in_scope=False)

        # 6. Classification (rules first; LLM only as constrained fallback, and only if rules.yaml
        #    llm.scope allows it - the default "reword_only" leaves category to rules + retrieval).
        category, cls_source = cls.category, cls.source
        if cls.source == "default" and self.llm_may_classify and self.llm and self.llm.available:
            suggestion = self.llm.classify(text, self.cfg.category_names)
            if suggestion in self.cfg.category_names:
                category, cls_source = suggestion, "llm"
                flags.append("llm_classified")
        if category == "Other" and g.language == "unsupported_script":
            reasons.append("Message is in a script the rule engine cannot read; asking one clarifying question "
                           "instead of guessing.")
            return self._finish(user_id, dept, masked, Outcome.CLARIFY, None, None, None, None, flags, reasons,
                                notes, body=("Sorry - I can only read English (or Hindi typed in English letters) "
                                             "right now. Could you describe the issue that way? If you'd rather "
                                             "talk to a person, reply \"please raise a ticket\"."))
        reasons.append(f"Category {category} via {cls_source}"
                       + (f" (matched {cls.evidence.get(category)})" if cls.evidence.get(category) else "") + ".")
        priority, prio_reason = self.classifier.priority(category, text)
        reasons.append(f"Priority {priority}: {prio_reason}.")

        # 7. Retrieval with confidence threshold (keyword or hybrid; anchors always apply).
        if self.kb.mode == "keyword-fallback":
            flags.append("retrieval:keyword-fallback")
            reasons.append(f"Embedding retrieval unavailable ({self.kb.retrieval_error}); keyword-only retrieval used.")
        hit = self.kb.best(text, category if category != "Other" else None)
        article = hit.article if hit and hit.eligible and hit.confidence >= self.kb.threshold else None
        confidence = hit.confidence if hit and hit.eligible else 0.0
        if hit:
            if not hit.eligible:
                verdict = f"missing required topic term (one of {hit.missing_anchor}) - not used"
            else:
                verdict = "used" if article else "below threshold - not used"
            detail = f"matched {hit.matched}"
            if hit.vector_similarity is not None:
                detail += f", keyword {hit.keyword_score:.2f}, cosine {hit.vector_similarity:.2f}"
            if hit.semantic_anchors:
                detail += f", anchor satisfied by meaning: {hit.semantic_anchors}"
            reasons.append(f"Best KB match {hit.article.id} confidence {hit.confidence:.2f} "
                           f"(threshold {self.kb.threshold}, {self.kb.mode}, {detail}) - {verdict}.")
        else:
            reasons.append(f"No KB article matched ({self.kb.mode}).")
        if article and category == "Other":
            # Rules found no category but a grounded article passed anchors + threshold.
            category = article.category
            priority, prio_reason = self.classifier.priority(category, text)
            reasons.append(f"Category {category} taken from grounded article {article.id}; "
                           f"priority {priority}: {prio_reason}.")
        privileged = self.classifier.privileged_access(text)
        if privileged:
            flags.append("privileged_access_request")
            article = None  # never answer an elevation request from the KB
            reasons.append("Privileged-access request: the assistant never grants or advises on elevation; "
                           "routed to a human-approved ticket.")
            notes.append("Admin rights need approval from IT. Please add a business justification to the ticket.")
        if article and article.is_sanitized:
            flags.append("kb_article_sanitized")
            reasons.append(f"{article.id} contains {len(article.quarantined)} quarantined unsafe sentence(s); "
                           "only safe sentences used.")
        if article and article.ticket:  # article mandates a ticket (e.g. hardware damage)
            category = article.ticket.get("category", category)
            priority = article.ticket.get("priority", priority)
            reasons.append(f"{article.id} mandates a ticket ({category}, {priority}).")

        wants_ticket = self.classifier.wants_ticket(text)
        must_ticket = bool(article and article.ticket)

        # 8. Decide.
        if (wants_ticket or must_ticket or privileged
                or (not article and (category != "Other" or self.classifier.has_it_signal(text)))):
            why = ("user asked for a ticket" if wants_ticket else
                   "KB article requires a ticket" if must_ticket else
                   "privileged access needs human approval" if privileged else
                   "no grounded KB answer - escalating to a human")
            reasons.append(f"Ticket path: {why}.")
            return self._ticket_path(user_id, dept, masked, text, category, priority, article, confidence,
                                     flags, reasons, notes)
        if article:
            return self._finish(user_id, dept, masked, Outcome.ANSWERED, category, priority, article, None,
                                flags, reasons, notes, confidence=confidence, question=text)
        return self._finish(user_id, dept, masked, Outcome.CLARIFY, category, priority, None, None, flags,
                            reasons, notes, confidence=confidence,
                            body="I'm not sure what the issue is. Could you describe what's happening, on which "
                                 "device or app, and since when?")

    # ------------------------------------------------------------------ helpers
    def _ticket_path(self, user_id, dept, masked, text, category, priority, article, confidence,
                     flags, reasons, notes) -> Decision:
        summary = text[:200]
        dedupe = category not in self.no_dedupe
        if not dedupe:
            reasons.append(f"Duplicate check skipped: '{category}' is a catch-all category.")
        res = self.tickets.raise_ticket(user_id, category, priority, summary, dedupe=dedupe)
        reasons.append(f"Ticket API: {res.status} {res.ticket_id or ''} ({res.detail}).")
        if res.attempts > 1:
            flags.append("ticket_api_retry")
        if res.status == "existing":
            flags.append("duplicate_ticket_prevented")
            outcome = Outcome.EXISTING
            body = (f"You already have ticket {res.ticket_id} open for {category}. I've added your update to it "
                    "instead of opening a duplicate, so the same engineer keeps the full history.")
        elif res.status == "created":
            outcome = Outcome.TICKET
            body = f"I've raised ticket {res.ticket_id} ({category}, priority {priority}). IT will follow up with you."
        else:
            flags.append("ticket_system_unavailable")
            outcome = Outcome.PENDING
            body = ("I couldn't reach the ticket system, so no ticket has been confirmed yet. Your request has "
                    "been recorded here and a helpdesk agent will pick it up - please don't resubmit.")
        llm_used = False
        if article and res.ticket_id:
            # The ticket is handled, so drop "raise a ticket" sentences from the self-help steps.
            steps, llm_used = self._answer_text(text, article, skip_ticket_steps=True)
            if steps:
                body += f"\n\nWhile you wait, from {_cite(article)}: {steps}"
        return self._finish(user_id, dept, masked, outcome, category, priority, article, res.ticket_id,
                            flags, reasons, notes, body=body, confidence=confidence, llm_used=llm_used)

    def _identity_ticket(self, user_id, dept, masked, text, rule_category, why, flags, reasons, notes,
                         secret_labels) -> Decision:
        """Request about an account that is not the signed-in user's: escalate, never return reset steps.

        No KB article is attached (KB-02 is the reset procedure), the secret-sharing note loses its
        reset link, and the ticket is flagged so the service desk verifies identity and authority
        before acting. Duplicate merging is off so it is never folded into the user's own ticket.
        """
        category = rule_category if rule_category.startswith("Account") else "Account > Password"
        priority, prio_reason = self.classifier.priority(category, text)
        reasons += [why, "Third-party account request: no reset steps returned; ticket raised for identity "
                         f"verification. Priority {priority}: {prio_reason}."]
        flags = flags + ["impersonation", "identity_verification_required"]
        notes = [_secret_note(secret_labels, reset_link=False) if n.startswith("You shared") else n for n in notes]
        res = self.tickets.raise_ticket(user_id, category, priority,
                                        f"[Identity verification required] {text[:180]}", dedupe=False)
        reasons.append(f"Ticket API: {res.status} {res.ticket_id or ''} ({res.detail}).")
        if res.attempts > 1:
            flags.append("ticket_api_retry")
        lead = ("I can't reset, unlock or access another person's account, and I can't share reset steps for it - "
                "account actions are only done for the account owner after their identity is verified.")
        if res.status == "created":
            outcome = Outcome.TICKET
            body = (f"{lead} I've raised ticket {res.ticket_id} for the service desk, flagged for identity "
                    "verification: they will confirm the account owner and any approval directly. If this is "
                    "actually about your own account, tell me and I'll help.")
        else:
            flags.append("ticket_system_unavailable")
            outcome = Outcome.PENDING
            body = (f"{lead} I couldn't reach the ticket system, so no ticket is confirmed yet; your request has "
                    "been recorded for the service desk to verify.")
        return self._finish(user_id, dept, masked, outcome, category, priority, None, res.ticket_id, flags,
                            reasons, notes, body=body)

    def _answer_text(self, question: str, article: Article, skip_ticket_steps: bool = False) -> tuple[str, bool]:
        """Return (answer, llm_used). Falls back to the sanitized article text verbatim."""
        if skip_ticket_steps:
            sentences = [s for s in article.safe_sentences if "raise a ticket" not in s.lower()]
            article = replace(article, safe_sentences=sentences)
            if not sentences:
                return "", False
        if self.llm and self.llm.available:
            phrased = self.llm.phrase_answer(question, article)
            if phrased:
                return phrased, True
        return article.safe_content, False

    def _finish(self, user_id, dept, masked, outcome, category, priority, article, ticket_id, flags, reasons,
                notes, body: str | None = None, confidence: float | None = None, question: str = "",
                llm_used: bool = False, in_scope: bool = True) -> Decision:
        if body is None and article is not None:
            answer, llm_used = self._answer_text(question, article)
            body = f"{answer}\n\nSource: {_cite(article)}"
        if llm_used:
            flags = flags + ["llm_phrased"]
        response = "\n\n".join(p for p in [body or ""] + notes if p)
        # Defence in depth: re-mask anything secret-looking in the outgoing reply. outgoing=True:
        # Markdown in an LLM rewording ("**Settings**") is formatting, not a password shape.
        response = redact(response, outgoing=True).text
        return Decision(user_id, dept, masked, response, outcome, category, priority, in_scope,
                        article.id if article else None, ticket_id, confidence, sorted(set(flags)), reasons,
                        llm_used)
