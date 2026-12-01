"""What aretenic.com's helpdesk asks Press about a school's site (agora 016 §4, §5).

agora calls these as the user holding only the School Provisioner role, the same user that sends
onboarding specs. They answer only for active sites with Aretenic installed:

- `manual_chapters`: the manual chapters the in-app help would retrieve for a question, from the
  site's own release (Aretenic ADR 102 §4), so a reply draft cites what the school's version says.
- `security_evidence`: the site's security and error logs around a signal, read through the agent
  as the dashboard's Logs tab does, and Press's own activity on the site. A line that looks like it
  carries a secret is dropped, not masked: the evidence goes to a model.
"""

import re
from datetime import datetime, timedelta

import frappe
from frappe.utils import add_days, get_datetime

from press.ai import help as ai_help
from press.ai.tokens import has_aretenic
from press.school_provisioning.install import PROVISIONER_ROLE

MAX_CHAPTERS = 8
CHAPTER_CHARS = 12_000
EVIDENCE_CHARS = 60_000
MAX_HOURS = 72
ACTIVITY_DAYS = 7
#: Site-level log files worth reading for a security ticket, rotated copies included. The
#: security log is written per site by seminary's `seminary.security` logger.
EVIDENCE_LOGS = re.compile(r"^(seminary\.security|frappe|scheduler)\.log(\.\d+)?$")
STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")
SECRET = re.compile(
	r"(?i)(authorization|bearer\s|api[_-]?secret|api[_-]?key\s*[=:]|password|passwd|pwd|secret\s*[=:]"
	r"|token\s*[=:\"']|\bsid\s*[=:]|cookie)"
	r"|[0-9a-fA-F]{32,}"
	r"|[A-Za-z0-9+_-]{40,}={0,2}"
)


def _site(name: str):
	"""The active Aretenic site, or the same refusal whether it is missing, archived or not ours."""
	name = str(name or "").strip().lower()
	site = frappe.get_doc("Site", name) if name and frappe.db.exists("Site", name) else None
	if not site or site.status == "Archived" or not has_aretenic(site):
		raise frappe.DoesNotExistError(f"No active Aretenic site {name or '(none)'}")
	return site


@frappe.whitelist(methods=["POST"])
def manual_chapters(site: str, question: str, limit: int = 5) -> list[dict]:
	"""[{code, title, text}] that best answer `question` in the site's manuals; [] when it has none."""
	frappe.only_for(PROVISIONER_ROLE)
	name = _site(site).name
	limit = min(max(int(limit or 5), 1), MAX_CHAPTERS)
	question = str(question or "")[: ai_help.MAX_QUESTION]
	found = ai_help.retrieve(name, question, [])[:limit]
	return [{"code": c.code, "title": c.title, "text": (c.text or "")[:CHAPTER_CHARS]} for c in found]


@frappe.whitelist(methods=["POST"])
def security_evidence(site: str, until: str | None = None, hours: int = 24) -> dict:
	"""The site's logs in the `hours` before `until` (UTC, the logs' clock; now by default), and
	Press's activity on it in the 7 days before."""
	frappe.only_for(PROVISIONER_ROLE)
	doc = _site(site)
	end = get_datetime(until) if until else datetime.utcnow()
	start = end - timedelta(hours=min(max(int(hours or 24), 1), MAX_HOURS))
	found: dict[str, list[str]] = {}
	errors: list[str] = []
	try:
		names = [x["name"] for x in (doc.server_logs or []) if EVIDENCE_LOGS.match(x.get("name") or "")]
	except Exception as exc:
		names, errors = [], [f"log list: {type(exc).__name__}"]
	for log in names:
		try:
			text = (doc.get_server_log(log) or {}).get(log) or ""
		except Exception as exc:
			errors.append(f"{log}: {type(exc).__name__}")
			continue
		lines = _redact_lines(_in_window(text.splitlines(), start, end))
		if lines:
			found[log] = lines
	logs, truncated = _cap(found, EVIDENCE_CHARS)
	return {
		"site": doc.name,
		"from": str(start),
		"until": str(end),
		"logs": logs,
		"activity": _activity(doc.name, end),
		"truncated": truncated,
		"errors": errors,
	}


def _in_window(lines: list[str], start: datetime, end: datetime) -> list[str]:
	"""Lines stamped inside [start, end]; an unstamped line (a traceback) follows the one before."""
	kept, inside = [], False
	for line in lines:
		if m := STAMP.match(line):
			try:
				inside = start <= datetime.fromisoformat(m.group(1).replace("T", " ")) <= end
			except ValueError:
				inside = False
		if inside:
			kept.append(line)
	return kept


def _redact_lines(lines: list[str]) -> list[str]:
	"""Drop every line that looks like it holds a secret: a header, a key, a long token."""
	return [line for line in lines if not SECRET.search(line)]


def _cap(logs: dict[str, list[str]], limit: int) -> tuple[dict[str, str], bool]:
	"""Each log's newest lines, sharing `limit` characters evenly; whether anything was cut."""
	if not logs:
		return {}, False
	share = limit // len(logs)
	out, truncated = {}, False
	for name, lines in logs.items():
		kept, size = [], 0
		for line in reversed(lines):
			if size + len(line) + 1 > share:
				truncated = True
				break
			kept.append(line)
			size += len(line) + 1
		out[name] = "\n".join(reversed(kept))
	return out, truncated


def _activity(site: str, end: datetime) -> list[dict]:
	"""Press's activity on the site in the week before `end`. Press stamps it in its own time zone,
	the logs in UTC, so the window runs a day past `end` rather than miss the last hours."""
	return frappe.get_all(
		"Site Activity",
		filters={"site": site, "creation": ("between", [add_days(end, -ACTIVITY_DAYS), add_days(end, 1)])},
		fields=["creation", "action", "owner", "reason"],
		order_by="creation asc",
	)
