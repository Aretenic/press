"""Hosted AI for Aretenic sites (Aretenic ADR 065b, and 102 for in-app help).

A site's AI tasks call `proxy` with the Anthropic Messages API and their own token in place of an
API key. Press forwards the call with its own key, prices it from `AI Model Price`, spends the
school's credits (045c §5), and answers with the provider's reply plus the call's cost in headers,
so the site's usage log shows the real cost. Prompts and replies are never kept.

- `tokens` gives each Aretenic site its token, as geocoding does (053 §3-§5).
- `proxy` answers the sites' calls.
"""

from __future__ import annotations

import frappe
from frappe.utils import flt, nowdate
from frappe.utils.password import get_decrypted_password

SETTINGS = "AI Proxy Settings"
TOKEN = "AI Token"
PRICE = "AI Model Price"
USAGE = "AI Proxy Usage"
TASK, HELP = "Task", "Help"
ANTHROPIC, OPENAI = "Anthropic", "OpenAI"

# Anthropic's list prices per million tokens (claude-api reference, cached 2026-11-03). Created once;
# operators keep them current on Desk. Cache writes are 1.25x input for 5 minutes, 2x for an hour.
STARTING_PRICES = {
	"claude-opus-5-5": (4.0, 20.0, 0.20),
	"claude-sonnet-5-5": (2.0, 10.0, 0.10),
	"claude-haiku-5-5": (0.10, 0.50, 0.01),
	"claude-fable-5-2": (8.0, 40.0, 0.20),
}
# OpenAI's list prices per million tokens (input, output, cached input), for grading panels that need
# a second family (aretenic 091 §6). OpenAI caches by itself and bills no cache writes. Check them on
# Desk before turning OpenAI on.
STARTING_OPENAI_PRICES = {
	"gpt-5.1": (1.25, 10.0, 0.125),
	"gpt-5-mini": (0.25, 2.0, 0.025),
}


def settings():
	return frappe.get_cached_doc(SETTINGS)


def enabled() -> bool:
	return bool(settings().enabled and base_url())


def base_url() -> str:
	return (settings().base_url or "").rstrip("/")


def api_key(purpose: str = TASK, provider: str = ANTHROPIC) -> str | None:
	if provider == OPENAI:
		field = "openai_api_key"
	else:
		field = "help_api_key" if purpose == HELP else "anthropic_api_key"
	return get_decrypted_password(SETTINGS, SETTINGS, field, raise_exception=False)


def openai_offered() -> bool:
	"""OpenAI models are served only while the check is on and our key is set (065b, 2026-12-03)."""
	return bool(settings().openai_enabled and api_key(TASK, OPENAI))


def seed_prices() -> None:
	# Rows from before the provider column are Anthropic's.
	frappe.db.sql("update `tabAI Model Price` set provider = %s where ifnull(provider, '') = ''", ANTHROPIC)
	rows = [(m, ANTHROPIC, p, round(p[0] * 1.25, 4), round(p[0] * 2, 4)) for m, p in STARTING_PRICES.items()]
	rows += [(m, OPENAI, p, 0, 0) for m, p in STARTING_OPENAI_PRICES.items()]
	for model, provider, (inp, out, read), write, write_1h in rows:
		if frappe.db.exists(PRICE, model):
			continue
		frappe.get_doc(
			{
				"doctype": PRICE,
				"model": model,
				"provider": provider,
				"enabled": 1,
				"input_per_mtok": inp,
				"output_per_mtok": out,
				"cache_read_per_mtok": read,
				"cache_write_per_mtok": write,
				"cache_write_1h_per_mtok": write_1h,
			}
		).insert(ignore_permissions=True)


def price_of(model: str, provider: str = ANTHROPIC):
	"""An allowed model's price row, only under the provider that sells it."""
	return frappe.db.get_value(PRICE, {"model": model, "enabled": 1, "provider": provider}, "*", as_dict=True)


def openai_usage(usage: dict) -> dict:
	"""A Chat Completions `usage` in the Messages API's shape, so `cost` and `count` take both.
	Cached prompt tokens are part of `prompt_tokens`; reasoning tokens are part of `completion_tokens`."""
	cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
	return {
		"input_tokens": max(int(usage.get("prompt_tokens") or 0) - cached, 0),
		"output_tokens": int(usage.get("completion_tokens") or 0),
		"cache_read_input_tokens": cached,
	}


def cost(price, usage: dict) -> float:
	"""USD for one reply's `usage`, as the Messages API reports it (065b §3)."""
	million = 1_000_000
	write_1h = flt((usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens"))
	write_5m = flt(usage.get("cache_creation_input_tokens")) - write_1h
	searches = flt((usage.get("server_tool_use") or {}).get("web_search_requests"))
	return round(
		flt(usage.get("input_tokens")) * flt(price.input_per_mtok) / million
		+ flt(usage.get("output_tokens")) * flt(price.output_per_mtok) / million
		+ flt(usage.get("cache_read_input_tokens")) * flt(price.cache_read_per_mtok) / million
		+ write_5m * flt(price.cache_write_per_mtok) / million
		+ write_1h * flt(price.cache_write_1h_per_mtok or price.cache_write_per_mtok) / million
		+ searches * flt(settings().web_search_usd_per_1000) / 1000,
		6,
	)


def count(site: str, purpose: str, model: str, usage: dict | None, usd: float, refused: bool = False) -> None:
	"""One call on today's row. Committed at once: the provider bills the attempt (as 053, 094)."""
	usage = usage or {}
	day = nowdate()
	values = {
		"calls": 0 if refused else 1,
		"refused": 1 if refused else 0,
		"input_tokens": int(usage.get("input_tokens") or 0),
		"output_tokens": int(usage.get("output_tokens") or 0),
		"cache_read_tokens": int(usage.get("cache_read_input_tokens") or 0),
		"cache_write_tokens": int(usage.get("cache_creation_input_tokens") or 0),
		"web_searches": int((usage.get("server_tool_use") or {}).get("web_search_requests") or 0),
		"usd_cost": flt(usd),
	}
	columns = ", ".join(f"`{k}`" for k in values)
	params = ", ".join(f"%({k})s" for k in values)
	updates = ", ".join(f"`{k}` = `{k}` + %({k})s" for k in values)
	frappe.db.sql(
		f"""insert into `tabAI Proxy Usage`
			(name, site, date, purpose, model, {columns}, creation, modified, owner, modified_by, docstatus, idx)
		values (%(name)s, %(site)s, %(date)s, %(purpose)s, %(model)s, {params},
			now(6), now(6), 'Administrator', 'Administrator', 0, 0)
		on duplicate key update {updates}, modified = now(6)""",
		{
			"name": f"{site}|{day}|{purpose}|{model}",
			"site": site,
			"date": day,
			"purpose": purpose,
			"model": model,
			**values,
		},
	)
	if not frappe.flags.in_test:
		frappe.db.commit()  # nosemgrep: counted even if the request fails later (module docstring)


def month_cost(site: str, purpose: str) -> float:
	day = nowdate()
	return flt(
		frappe.db.sql(
			"""select coalesce(sum(usd_cost), 0) from `tabAI Proxy Usage`
			where site = %s and purpose = %s and date >= %s""",
			(site, purpose, day[:8] + "01"),
		)[0][0]
	)
