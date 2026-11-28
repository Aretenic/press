"""In-app help for Aretenic sites: answers from the site's own manuals, on our account (ADR 102).

The site sends only the question, the user's language and role names, the page and the app
versions (102 §2). Press holds the prompt, the models and the site's manual chapters (uploaded by
the site when they change), finds the chapters itself, and composes the requests (§4), so the help
cannot be used as general AI. Two steps (§6): a small model decides whether the question is about
using the software and which retrieved chapters cover it; only then the answering model writes from
those chapters, citing their codes. "This didn't help" opens a Helpdesk ticket on aretenic.com (§7),
and each week the questions it could not answer go to agora as one development item (§8). Questions
and answers are kept 90 days, then cleared to counts (§9).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter

import frappe
import requests
from frappe.utils import add_days, flt, now_datetime, nowdate

from press import ai

CHAPTER = "AI Help Chapter"
LOG = "AI Help Log"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
MAX_QUESTION = 1000
RETRIEVE = 5
ANSWER_CHARS = 60_000  # the chapters given to the answering model
KEEP_DAYS = 90
AGORA_TICKET_METHOD = "agora.support.open_ticket"
AGORA_GAPS_METHOD = "agora.support.receive_help_gaps"

OFF_TOPIC = (
	"I can only help with using the software: how to do something, or where to find it. "
	"For anything else, please ask your school."
)
NOT_COVERED = (
	"I don't know: the manuals for your version don't cover this. Choose \"This didn't help\" to send "
	"your question to Aretenic support."
)
CAPPED = 'The help has answered all it can for now. Choose "This didn\'t help" to ask Aretenic support.'

CLASSIFY_PROMPT = """You sort questions sent to the in-app help of a school administration system.
Decide two things about the question:
1. about_software: true only if it asks how to do something in the software, or where something is
   in it. Questions about anything else (school policy, theology, accreditation advice, legal
   advice, general knowledge, writing for the user) are false.
2. covered_by: the codes of the chapters below that contain what is needed to answer it. Leave it
   empty if none do. Never include a chapter only because its title is close.

Chapters:
{chapters}"""

ANSWER_PROMPT = """You are the in-app help of a school administration system. Answer the user's
question using only the manual chapters below, which are the manuals for the version their site
runs. Rules:
- Answer only how to do something in the software, from these chapters. If they do not contain the
  answer, say you don't know and suggest sending the question to support. Never guess.
- Cite each chapter you use by its code in square brackets, like [SWM-SIS-GRADES-SEND].
- Write in the user's language ({language}). Be brief: steps as a short numbered list.
- Do not give legal, accreditation or policy advice beyond what a chapter says.
- The user's roles are: {roles}. They are on the page: {route}.

Chapters:
{chapters}"""


class HelpRefused(Exception):
	def __init__(self, status: int, message: str):
		super().__init__(message)
		self.status, self.message = status, message


def enabled() -> bool:
	s = ai.settings()
	return bool(ai.enabled() and s.help_enabled and ai.api_key(ai.HELP))


# ---------------------------------------------------------------------------------- manuals


def upload_manuals(site: str, chapters: list) -> dict:
	"""Replace the site's chapters with what it sent (102 §4). Only the site's own help reads them."""
	if not isinstance(chapters, list):
		raise HelpRefused(400, "chapters must be a list")
	keep = set()
	for c in chapters:
		code = str((c or {}).get("code") or "")[:140]
		if not code:
			continue
		keep.add(code)
		values = {
			"title": str(c.get("title") or "")[:140],
			"audience": "\n".join(str(r) for r in (c.get("audience") or []))[:1000],
			"hash": str(c.get("hash") or "")[:140],
			"text": str(c.get("text") or "")[:1_000_000],
		}
		name = frappe.db.get_value(CHAPTER, {"site": site, "code": code})
		if name:
			frappe.db.set_value(CHAPTER, name, values)
		else:
			frappe.get_doc({"doctype": CHAPTER, "site": site, "code": code, **values}).insert(
				ignore_permissions=True
			)
	for name in frappe.get_all(
		CHAPTER, filters={"site": site, "code": ("not in", list(keep) or ["-"])}, pluck="name"
	):
		frappe.delete_doc(CHAPTER, name, ignore_permissions=True, force=True)
	return {"chapters": len(keep)}


def manual_hashes(site: str) -> dict:
	return dict(frappe.get_all(CHAPTER, filters={"site": site}, fields=["code", "hash"], as_list=True))


# ---------------------------------------------------------------------------------- retrieval

WORD = re.compile(r"[^\W\d_]{3,}", re.UNICODE)


def _words(text: str) -> list:
	return [w.lower() for w in WORD.findall(text or "")]


def _slug(role: str) -> str:
	return re.sub(r"[^a-z0-9]+", "-", (role or "").lower()).strip("-")


def retrieve(site: str, question: str, roles: list) -> list:
	"""The chapters that best match the question, BM25 over title and text, with a lift for
	chapters written for the user's roles (102 §3)."""
	chapters = frappe.get_all(CHAPTER, filters={"site": site}, fields=["code", "title", "audience", "text"])
	if not chapters:
		return []
	terms = set(_words(question))
	docs = [(c, Counter(_words(c.title) * 3 + _words(c.text))) for c in chapters]
	n = len(docs)
	avg = sum(sum(t.values()) for _c, t in docs) / n or 1
	df = Counter(w for _c, t in docs for w in set(t) if w in terms)
	mine = {_slug(r) for r in roles or []}
	scored = []
	for c, tf in docs:
		length = sum(tf.values()) or 1
		score = 0.0
		for w in terms:
			if not tf[w]:
				continue
			idf = math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
			score += idf * tf[w] * 2.2 / (tf[w] + 1.2 * (0.25 + 0.75 * length / avg))
		if score and mine & {_slug(a) for a in (c.audience or "").split("\n")}:
			score *= 1.3
		if score:
			scored.append((score, c))
	scored.sort(key=lambda s: -s[0])
	return [c for _s, c in scored[:RETRIEVE]]


# ---------------------------------------------------------------------------------- models


def _anthropic(body: dict) -> tuple[dict, float]:
	"""One call on the help key; returns (reply, USD cost)."""
	price = ai.price_of(body["model"])
	if not price:
		raise HelpRefused(503, f"The help model {body['model']} has no price")
	response = requests.post(
		ANTHROPIC_URL,
		json=body,
		headers={
			"x-api-key": ai.api_key(ai.HELP),
			"anthropic-version": ANTHROPIC_VERSION,
			"content-type": "application/json",
		},
		timeout=120,
	)
	if response.status_code != 200:
		raise HelpRefused(502, f"The provider answered {response.status_code}")
	reply = response.json()
	return reply, ai.cost(price, reply.get("usage") or {})


def _text(reply: dict) -> str:
	return "".join(b.get("text") or "" for b in reply.get("content") or [] if b.get("type") == "text").strip()


def classify(question: str, found: list) -> tuple[dict, float]:
	listing = "\n".join(f"- {c.code}: {c.title}. {(c.text or '')[:300]}" for c in found) or "(none)"
	reply, usd = _anthropic(
		{
			"model": ai.settings().help_classify_model or "claude-haiku-5-5",
			"max_tokens": 300,
			"system": CLASSIFY_PROMPT.format(chapters=listing),
			"messages": [{"role": "user", "content": question}],
			"output_config": {
				"effort": "low",
				"format": {
					"type": "json_schema",
					"schema": {
						"type": "object",
						"properties": {
							"about_software": {"type": "boolean"},
							"covered_by": {"type": "array", "items": {"type": "string"}},
						},
						"required": ["about_software", "covered_by"],
						"additionalProperties": False,
					},
				},
			},
		}
	)
	try:
		verdict = json.loads(_text(reply))
	except ValueError:
		verdict = {"about_software": False, "covered_by": []}
	codes = {c.code for c in found}
	verdict["covered_by"] = [code for code in verdict.get("covered_by") or [] if code in codes]
	return verdict, usd


def answer(question: str, chapters: list, language: str, roles: list, route: str) -> tuple[str, float]:
	text, budget = [], ANSWER_CHARS
	for c in chapters:
		part = f"[{c.code}] {c.title}\n{(c.text or '')[:budget]}"
		text.append(part)
		budget -= len(part)
		if budget <= 0:
			break
	reply, usd = _anthropic(
		{
			"model": ai.settings().help_answer_model or "claude-sonnet-5-5",
			"max_tokens": 1500,
			"system": ANSWER_PROMPT.format(
				language=language or "en",
				roles=", ".join(roles or []) or "unknown",
				route=route or "unknown",
				chapters="\n\n".join(text),
			),
			"messages": [{"role": "user", "content": question}],
			"output_config": {"effort": "low"},
		}
	)
	return _text(reply), usd


# ---------------------------------------------------------------------------------- asking


def user_key(site: str, user: str) -> str:
	return hashlib.sha256(f"{site}|{user}".encode()).hexdigest()[:32]


def _log(site: str, key: str, outcome: str, **values) -> str:
	return (
		frappe.get_doc({"doctype": LOG, "site": site, "user_key": key, "outcome": outcome, **values})
		.insert(ignore_permissions=True)
		.name
	)


def ask(site: str, body: dict) -> dict:
	"""One question (102 §1-§6). Returns {"answer", "chapters", "outcome", "log"}."""
	question = str(body.get("question") or "").strip()[:MAX_QUESTION]
	if not question:
		raise HelpRefused(400, "question is required")
	roles = [str(r)[:140] for r in body.get("roles") or []][:50]
	language, route = str(body.get("language") or "en")[:10], str(body.get("route") or "")[:200]
	key = user_key(site, str(body.get("user") or ""))
	common = {
		"language": language,
		"route": route,
		"question": question,
		"versions": json.dumps(body.get("versions") or {})[:1000],
	}
	s = ai.settings()
	asked_today = frappe.db.count(LOG, {"site": site, "user_key": key, "creation": (">=", nowdate())})
	if ai.month_cost(site, ai.HELP) >= flt(s.help_site_monthly_usd) or asked_today >= int(
		s.help_user_daily_questions or 0
	):
		name = _log(site, key, "Capped", answer=CAPPED, **common)
		return {"answer": CAPPED, "chapters": [], "outcome": "Capped", "log": name}
	found = retrieve(site, question, roles)
	verdict, usd = classify(question, found)
	top = found[0].code if found else None
	if not verdict.get("about_software"):
		ai.count(site, ai.HELP, s.help_classify_model or "help", {}, usd)
		name = _log(site, key, "Off topic", answer=OFF_TOPIC, usd_cost=usd, top_chapter=top, **common)
		return {"answer": OFF_TOPIC, "chapters": [], "outcome": "Off topic", "log": name}
	covering = [c for c in found if c.code in verdict["covered_by"]]
	if not covering:
		ai.count(site, ai.HELP, s.help_classify_model or "help", {}, usd)
		name = _log(site, key, "Not covered", answer=NOT_COVERED, usd_cost=usd, top_chapter=top, **common)
		return {"answer": NOT_COVERED, "chapters": [], "outcome": "Not covered", "log": name}
	text, more = answer(question, covering, language, roles, route)
	usd += more
	ai.count(site, ai.HELP, s.help_answer_model or "help", {}, usd)
	cited = [c.code for c in covering if f"[{c.code}]" in text] or [c.code for c in covering]
	name = _log(
		site, key, "Answered", answer=text, chapters="\n".join(cited), usd_cost=usd, top_chapter=top, **common
	)
	return {"answer": text, "chapters": cited, "outcome": "Answered", "log": name}


def escalate(site: str, body: dict) -> dict:
	"""'This didn't help': a Helpdesk ticket on aretenic.com with the context (102 §7). The name and
	email are the user's own, confirmed on the site before sending; Press passes them on and keeps
	neither."""
	log = frappe.get_doc(LOG, str(body.get("log") or ""))
	if log.site != site:
		raise HelpRefused(404, "Not found")
	if log.ticket:
		return {"ticket": log.ticket}
	settings = frappe.get_single("School Provisioning Settings")
	secret = settings.get_password("agora_api_secret", raise_exception=False)
	if not (settings.agora_url and settings.agora_api_key and secret):
		raise HelpRefused(503, "Support tickets are not configured")
	response = requests.post(
		f"{settings.agora_url.rstrip('/')}/api/method/{AGORA_TICKET_METHOD}",
		json={
			"site": site,
			"name": str(body.get("name") or "")[:140],
			"email": str(body.get("email") or "")[:140],
			"question": log.question,
			"answer": log.answer,
			"chapters": log.chapters,
			"route": log.route,
			"versions": log.versions,
			"note": str(body.get("note") or "")[:2000],
		},
		headers={"Authorization": f"token {settings.agora_api_key}:{secret}"},
		timeout=30,
	)
	if response.status_code != 200:
		raise HelpRefused(502, "aretenic.com did not take the ticket")
	ticket = str((response.json().get("message") or {}).get("ticket") or "")
	log.db_set({"outcome": "Escalated", "ticket": ticket})
	return {"ticket": ticket}


# ---------------------------------------------------------------------------------- scheduled


def weekly_gaps() -> int:
	"""Last week's unanswered and escalated questions, grouped by their closest chapter, to agora
	as one development item (102 §8)."""
	since = add_days(nowdate(), -7)
	rows = frappe.get_all(
		LOG,
		filters={
			"outcome": ("in", ["Not covered", "Escalated"]),
			"creation": (">=", since),
			"texts_cleared": 0,
		},
		fields=["top_chapter", "question", "outcome"],
	)
	if not rows:
		return 0
	groups: dict = {}
	for r in rows:
		groups.setdefault(r.top_chapter or "(no chapter)", []).append(
			{"question": r.question, "outcome": r.outcome}
		)
	settings = frappe.get_single("School Provisioning Settings")
	secret = settings.get_password("agora_api_secret", raise_exception=False)
	if not (settings.agora_url and settings.agora_api_key and secret):
		return 0
	try:
		requests.post(
			f"{settings.agora_url.rstrip('/')}/api/method/{AGORA_GAPS_METHOD}",
			json={"week_ending": nowdate(), "groups": groups},
			headers={"Authorization": f"token {settings.agora_api_key}:{secret}"},
			timeout=30,
		).raise_for_status()
	except Exception:
		frappe.log_error("Help gaps not sent to agora")
		return 0
	return len(rows)


def clear_old() -> int:
	"""Daily: after 90 days a question and its answer are cleared; the row stays as a count (§9)."""
	names = frappe.get_all(
		LOG,
		filters={"creation": ("<", add_days(now_datetime(), -KEEP_DAYS)), "texts_cleared": 0},
		pluck="name",
	)
	for name in names:
		frappe.db.set_value(
			LOG, name, {"question": None, "answer": None, "versions": None, "texts_cleared": 1}
		)
	return len(names)
