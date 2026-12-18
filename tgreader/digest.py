"""Daily digest: selection, rendering, storage. Web-first (Phase 5).

Runs entirely in the web process: selection is plain SQL and the model call is
the same outbound chat completion /api/suggest already makes. This module must
never open a Telegram client -- the worker owns the session.

Push delivery (Telegram DM) is deliberately NOT implemented (2026-12-10): the
digest is read on /digest, and digests.delivered_to stays NULL until a
delivery path is wanted.

The selection rules are the ones the original plan promised and the channel
card in the UI states: every post of a favorite (starred) channel is included
unconditionally; every other post must beat its own channel's median views,
carry an external link, or match a keyword. Each pick's reason is recorded in
digest_items, so the day's digest is auditable rather than a black box.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from tgreader import db, llm
from tgreader.config import Config, load_config

# Non-starred channels contribute at most this many posts each, however loud.
MAX_PER_CHANNEL = 3
# ...and at most this many across all of them. Starred posts sit outside both
# caps: "every post of a favorite channel" is the feature's headline promise.
MAX_NONSTARRED_TOTAL = 30
# The renderer's hard cap. Carried over from the telegram_channels_digest
# skill as 25, raised to 40 after real-use tuning. The coverage sweep below is
# exempt from it: capping a favorite channel's posts out of the page would
# break the feature's headline promise.
MAX_STORIES = 40

MONTHS_RU = ("января", "февраля", "марта", "апреля", "мая", "июня",
             "июля", "августа", "сентября", "октября", "ноября", "декабря")

RUN_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

TYPE_LABELS = {"event": "📰", "longform": "📖", "analysis": "💭"}

# ---------------------------------------------------------------- settings
#
# .env holds the defaults and the API keys; /digest/settings stores overrides
# in app_settings (2026-12-12). Everything the digest reads goes through
# load_settings(), so the scheduler, Generate now and the page agree.

SETTINGS_PREFIX = "digest."

# Chat-completions providers the digest can use. Keys stay in .env (the
# settings table never holds secrets); a provider without a key is shown as
# unavailable rather than hidden, so the page says what to add.
PROVIDERS: dict[str, dict[str, Any]] = {
    "opencode-go": {
        "label": "OpenCode Go",
        "key_env": "OPENCODE_GO_API_KEY",
        # Ids as Go expects them, without the "opencode-go/" prefix. A hint
        # list for the datalist, not a whitelist: any id Go serves works.
        "models": ["deepseek-v4.1-flash", "glm-5.3", "glm-5.3-flash", "kimi-k3.1-pro",
                   "mimo-v2.6-flash", "qwen3.8-flash", "minimax-m3.1-flash"],
    },
    "openrouter": {
        "label": "OpenRouter",
        "key_env": "OPENROUTER_API_KEY",
        "url": "https://openrouter.ai/api/v1/chat/completions",
        "models": [],
    },
    "none": {
        "label": "No model (by channel, no clustering)",
        "key_env": None,
        "models": [],
    },
}

# (min, max) for each numeric knob. The page's inputs and the server agree on
# these; the server is the one that enforces them.
LIMITS = {
    "hour": (0, 23),
    "max_stories": (5, 100),
    "max_per_channel": (1, 20),
    "max_nonstarred_total": (0, 200),
    "max_tokens": (2000, 64000),
}
INSTRUCTIONS_MAX = 2000


@dataclass(frozen=True)
class DigestSettings:
    enabled: bool = True
    hour: int = 16
    max_stories: int = MAX_STORIES
    max_per_channel: int = MAX_PER_CHANNEL
    max_nonstarred_total: int = MAX_NONSTARRED_TOTAL
    keywords: list[str] = field(default_factory=list)
    provider: str = "opencode-go"
    model: str = "deepseek-v4.1-flash"
    max_tokens: int = 16000
    temperature: float = 0.2
    instructions: str = ""

    def as_form(self) -> dict[str, Any]:
        values = asdict(self)
        values["keywords"] = ", ".join(self.keywords)
        return values


def _defaults(config: Config) -> DigestSettings:
    return DigestSettings(enabled=config.digest_enabled, hour=config.digest_hour,
                          keywords=list(config.digest_keywords), model=config.llm_model)


def validate_settings(raw: dict[str, Any], base: DigestSettings) -> DigestSettings:
    """Parse form/stored values over `base`. Raises ValueError on a bad value.

    Unknown keys are ignored; missing keys keep `base`. Strings come from both
    the JSON body and the settings table, so every field accepts its text form.
    """
    out: dict[str, Any] = {}
    if "enabled" in raw:
        val = raw["enabled"]
        out["enabled"] = val if isinstance(val, bool) else str(val).strip().lower() in ("1", "true", "on", "yes")
    for name, (lo, hi) in LIMITS.items():
        if name not in raw:
            continue
        try:
            num = int(str(raw[name]).strip())
        except ValueError:
            raise ValueError(f"{name} must be a whole number") from None
        if not lo <= num <= hi:
            raise ValueError(f"{name} must be between {lo} and {hi}")
        out[name] = num
    if "temperature" in raw:
        try:
            temp = float(str(raw["temperature"]).strip())
        except ValueError:
            raise ValueError("temperature must be a number") from None
        if not 0.0 <= temp <= 1.5:
            raise ValueError("temperature must be between 0 and 1.5")
        out["temperature"] = temp
    if "keywords" in raw:
        val = raw["keywords"]
        items = val if isinstance(val, list) else str(val).split(",")
        out["keywords"] = [k.strip() for k in items if str(k).strip()]
    if "provider" in raw:
        provider = str(raw["provider"]).strip()
        if provider not in PROVIDERS:
            raise ValueError(f"unknown provider {provider!r}")
        out["provider"] = provider
    if "model" in raw:
        model = str(raw["model"]).strip()
        # Ids are short tokens ("glm-5.3", "vendor/model:free"); anything with
        # whitespace is a typo, not a model.
        if model and not re.fullmatch(r"[\w./:@+-]{1,120}", model):
            raise ValueError("model id looks wrong")
        out["model"] = model
    if "instructions" in raw:
        text = str(raw["instructions"]).strip()
        if len(text) > INSTRUCTIONS_MAX:
            raise ValueError(f"instructions must be at most {INSTRUCTIONS_MAX} characters")
        out["instructions"] = text
    settings = replace(base, **out)
    if settings.provider != "none" and not settings.model:
        raise ValueError("pick a model, or choose 'No model'")
    return settings


def load_settings(config: Config | None = None) -> DigestSettings:
    """Effective settings: .env defaults with the UI's overrides on top.

    A stored value that no longer validates (a limit tightened in code) is
    skipped field by field, so one stale row never blanks the whole page."""
    config = config or load_config()
    settings = _defaults(config)
    stored = {k[len(SETTINGS_PREFIX):]: v for k, v in db.get_settings(SETTINGS_PREFIX).items()}
    for name, value in stored.items():
        try:
            settings = validate_settings({name: value}, settings)
        except ValueError:
            continue
    return settings


def save_settings(raw: dict[str, Any], config: Config | None = None) -> DigestSettings:
    """Validate the whole form, then store every field. Raises ValueError."""
    config = config or load_config()
    settings = validate_settings(raw, load_settings(config))
    values = settings.as_form()
    db.set_settings({SETTINGS_PREFIX + k: ("1" if v is True else "0" if v is False else str(v))
                     for k, v in values.items()})
    return settings


def reset_settings() -> int:
    return db.delete_settings(SETTINGS_PREFIX)


def provider_status(config: Config) -> dict[str, dict[str, Any]]:
    """Per provider: label, whether its key is present, model hints."""
    keys = {"OPENCODE_GO_API_KEY": config.llm_api_key, "OPENROUTER_API_KEY": config.openrouter_api_key}
    return {
        name: {**spec, "has_key": spec["key_env"] is None or bool(keys.get(spec["key_env"]))}
        for name, spec in PROVIDERS.items()
    }


def llm_config(config: Config, settings: DigestSettings) -> Config | None:
    """The Config llm.chat should use for the digest, or None for no model
    (provider 'none', or the chosen provider's key is missing)."""
    if settings.provider == "none":
        return None
    if settings.provider == "openrouter":
        if not config.openrouter_api_key:
            return None
        return replace(config, llm_api_key=config.openrouter_api_key,
                       llm_url=PROVIDERS["openrouter"]["url"], llm_model=settings.model)
    if not config.llm_api_key:
        return None
    return replace(config, llm_model=settings.model)


def check_model(settings: DigestSettings, config: Config | None = None) -> dict[str, Any]:
    """One tiny call to the chosen model: is the id right and the key valid?"""
    config = config or load_config()
    cfg = llm_config(config, settings)
    if cfg is None:
        if settings.provider == "none":
            return {"ok": True, "message": "No model selected: the digest groups posts by channel."}
        key = PROVIDERS[settings.provider]["key_env"]
        return {"ok": False, "message": f"{key} is not set in .env"}
    started = time.monotonic()
    try:
        reply = llm.chat([{"role": "user", "content": 'Ответь одним словом: "ок".'}],
                         config=cfg, max_tokens=2000, temperature=0.0, timeout_s=90)
    except llm.LLMError as exc:
        return {"ok": False, "message": str(exc)}
    took = time.monotonic() - started
    return {"ok": True, "message": f"{cfg.llm_model} answered in {took:.1f}s: {reply.strip()[:60]!r}"}
REASON_LABELS = {"starred": "♥", "high_score": "👁", "has_link": "🔗", "keyword": "🔎"}


def today_run_date(now: datetime | None = None) -> str:
    """The UTC date a digest generated now belongs to."""
    now = now or datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%d")


def window_bounds(run_date: str, hour: int) -> tuple[str, str]:
    """[start, end) ISO bounds: the 24h ending at run_date's `hour` (UTC).

    Anchored, not "last 24h from now", so regenerating later the same day
    produces the same window, and a manual early run covers the day so far.
    """
    day = datetime.strptime(run_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end = day + timedelta(hours=hour)
    return (end - timedelta(days=1)).isoformat(), end.isoformat()


def _default_title(run_date: str) -> str:
    day = datetime.strptime(run_date, "%Y-%m-%d")
    return f"Дайджест — {day.day} {MONTHS_RU[day.month - 1]} {day.year}"


def _parse_links(raw: Any) -> list[str]:
    """posts.links is a TEXT column of JSON; decode at the boundary."""
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def select_posts(start: str, end: str, keywords: list[str] | None = None, *,
                 max_per_channel: int = MAX_PER_CHANNEL,
                 max_total: int = MAX_NONSTARRED_TOTAL) -> list[dict[str, Any]]:
    """Deterministic selection over the window: starred first, then a shortlist.

    Reason priority (recorded per post): keyword > has_link > high_score. The
    score orders same-channel picks and the global cut: a keyword hit is worth
    more than a link, which is worth more than any view ratio.
    """
    keywords = [k.lower() for k in (keywords or [])]
    medians = db.channel_median_views(end)
    rows = db.digest_candidate_posts(start, end)

    starred: list[dict[str, Any]] = []
    per_channel: dict[int, list[dict[str, Any]]] = {}
    seen_fingerprints: dict[int, set[str]] = {}

    for r in rows:
        post = dict(r)
        post["links_list"] = _parse_links(post.get("links"))
        if post["starred"]:
            post["reason"] = "starred"
            starred.append(post)
            continue

        text = (post.get("text") or "").lower()
        kw_hit = any(k in text for k in keywords)
        has_link = bool(post["links_list"])
        median = medians.get(post["channel_id"])
        views = post.get("views") or 0
        ratio = (views / median) if median else 0.0
        if not (kw_hit or has_link or ratio > 1.0):
            continue

        # Repost storms: within a channel, an older copy of a post whose newer
        # copy already qualified is not a second story. Rows arrive newest
        # first, so the first fingerprint seen is the one that counts.
        fp = post.get("fingerprint")
        if fp:
            seen = seen_fingerprints.setdefault(post["channel_id"], set())
            if fp in seen:
                continue
            seen.add(fp)

        if kw_hit:
            post["reason"], post["score"] = "keyword", 100.0
        elif has_link:
            post["reason"], post["score"] = "has_link", 10.0
        else:
            post["reason"], post["score"] = "high_score", min(ratio, 10.0)
        per_channel.setdefault(post["channel_id"], []).append(post)

    shortlisted: list[dict[str, Any]] = []
    for posts in per_channel.values():
        # Stable sort on -score keeps the SQL date-desc order as tiebreak.
        posts.sort(key=lambda p: -p["score"])
        shortlisted.extend(posts[:max_per_channel])
    shortlisted.sort(key=lambda p: -p["score"])
    shortlisted = shortlisted[:max_total]

    combined = starred + shortlisted
    combined.sort(key=lambda p: p["date"], reverse=True)
    return combined


# ---------------------------------------------------------------- rendering

def _compact(post: dict[str, Any]) -> dict[str, Any]:
    """What the model sees: enough text to cluster, never the whole post."""
    text = (post.get("text") or "").strip()
    return {
        "id": post["id"],
        "channel": post["title"],
        "date": post["date"],
        "views": post.get("views"),
        "text": text[:600],
        "links": post["links_list"][:3],
    }


_PROMPT_TEMPLATE = """Ты составляешь ежедневный дайджест Telegram-каналов на русском языке.

Правила:
1. Объединяй посты в истории по общим событиям и сущностям (люди, организации, места). Объединяй смело: пропущенное объединение хуже лишнего. Один пост, покрывающий несколько событий, может стоять в нескольких историях.
2. Раздели истории по 2–5 динамическим разделам по темам дня; названия разделов по-русски отражают сегодняшнее содержание. Если тема одна — один раздел.
3. Заголовок истории — одно полное предложение по-русски, синтез по всем её постам. Если синтез теряет ключевую деталь (имя, число, место), возьми первую фразу самого заметного поста. Никогда не склеивай два заголовка в один.
4. Тип истории: event — дискретное событие сейчас; longform — опубликованное расследование или лонгформ; analysis — комментарий, мнение, разбор.
5. Не больше {max_stories} исторей; при переполнении выбрасывай наименее значимые. В post_ids — ТОЛЬКО id из входа. В external — лучшая внешняя ссылка истории или null.
6. Каждый post_id из входа должен войти хотя бы в одну историю. Пост, который никуда не влезает (например, без текста, только медиа), поставь в последний раздел «Прочее» отдельной историей с заголовком вида «@канал, 12:34».

Ответ — ТОЛЬКО JSON без пояснений, схема:
{{"title": "Дайджест — DD месяца YYYY", "sections": [{{"title": "...", "stories": [{{"type": "event", "headline": "...", "post_ids": [1], "external": null}}]}}]}}"""


def build_prompt(max_stories: int = MAX_STORIES, instructions: str = "") -> str:
    """The clustering prompt with the live story cap. The author's own instructions
    from the settings page go after the rules, as extra wishes: they cannot
    change the JSON schema the parser depends on."""
    prompt = _PROMPT_TEMPLATE.format(max_stories=max_stories)
    if instructions.strip():
        prompt += ("\n\nДополнительные пожелания читателя (схему ответа не меняют):\n"
                   + instructions.strip())
    return prompt


def render_with_llm(candidates: list[dict[str, Any]], *, config: Config,
                    settings: DigestSettings | None = None) -> dict[str, Any]:
    """Cluster the day's posts into stories. Raises LLMError on any failure.

    The token budget is deliberately generous: a reasoning model thinks
    before it writes, and a 4k budget came back empty with finish_reason
    'length' (all 4k spent thinking). The matching timeout is 5 minutes --
    a big generation legitimately runs past the 90s classification default.
    """
    settings = settings or DigestSettings()
    max_stories = settings.max_stories
    payload = json.dumps([_compact(p) for p in candidates], ensure_ascii=False)
    reply = llm.chat(
        [{"role": "user", "content": build_prompt(max_stories, settings.instructions)
          + "\n\nПосты за сутки:\n" + payload}],
        config=config, max_tokens=settings.max_tokens,
        temperature=settings.temperature, timeout_s=300,
    )
    parsed = llm.parse_json_object(reply)

    known = {p["id"] for p in candidates}
    sections: list[dict[str, Any]] = []
    covered: set[int] = set()
    story_count = 0
    for section in (parsed.get("sections") or [])[:6]:
        if not isinstance(section, dict) or not (section.get("title") or "").strip():
            continue
        stories: list[dict[str, Any]] = []
        for story in (section.get("stories") or []):
            if story_count >= max_stories:
                break
            if not isinstance(story, dict):
                continue
            headline = (story.get("headline") or "").strip()
            if not headline:
                continue
            # Invented ids make the story unusable on the page (its source
            # links would 404); keep only ids that are really in the input.
            post_ids: list[int] = []
            for pid in (story.get("post_ids") or []):
                try:
                    pid_int = int(pid)
                except (TypeError, ValueError):
                    continue
                if pid_int in known and pid_int not in post_ids:
                    post_ids.append(pid_int)
            if not post_ids:
                continue
            stype = story.get("type") if story.get("type") in TYPE_LABELS else "event"
            external = story.get("external")
            stories.append({
                "type": stype,
                "headline": headline,
                "post_ids": post_ids,
                "external": external if isinstance(external, str) else None,
            })
            story_count += 1
            covered.update(post_ids)
        if stories:
            sections.append({"title": str(section["title"]).strip(), "stories": stories})
    # The model weaves the day's stories, but it can quietly drop posts it
    # cannot cluster -- and every post of a favorite channel is the feature's
    # promise. Anything left out lands in a catch-all section, cap-exempt.
    sweep = _sweep_leftovers(candidates, covered)
    if sweep:
        sections.append(sweep)
    if not sections:
        raise llm.LLMError("model returned no usable sections")
    return {"title": (parsed.get("title") or "").strip(), "sections": sections}


def _headline(text: str, limit: int = 140) -> str:
    text = (text or "").strip().replace("\n", " ")
    for sep in (". ", "! ", "? "):
        cut = text.find(sep)
        if 0 < cut < limit:
            return text[: cut + 1].strip()
    return text[:limit].rstrip() or "(без текста)"


def _sweep_leftovers(candidates: list[dict[str, Any]],
                     covered: set[int]) -> dict[str, Any] | None:
    """A final «Прочее из ленты» section holding every selected post the
    renderer left out. The digest's promise is inclusion, not elegance: a
    dropped post is a broken promise even when the clustering is beautiful."""
    leftovers = [p for p in candidates if p["id"] not in covered]
    if not leftovers:
        return None
    stories = []
    for post in leftovers:
        text = (post.get("text") or "").strip()
        if text:
            headline = _headline(text)
        else:
            headline = f"@{post['handle']}, {post['date'][11:16]} — пост без текста"
        stories.append({
            "type": "longform" if len(text) > 600 else "event",
            "headline": headline,
            "post_ids": [post["id"]],
            "external": post["links_list"][0] if post["links_list"] else None,
        })
    return {"title": "Прочее из ленты", "stories": stories}


def fallback_render(candidates: list[dict[str, Any]],
                    max_stories: int = MAX_STORIES) -> dict[str, Any]:
    """Deterministic digest for when the model call fails: one section per
    channel, each selected post its own story. No clustering -- the point is
    that the digest still exists, is still auditable, and never goes silent
    just because an API was down."""
    by_channel: dict[str, dict[str, Any]] = {}
    for post in candidates:
        by_channel.setdefault(post["handle"], {"title": post["title"], "posts": []})
        by_channel[post["handle"]]["posts"].append(post)

    sections: list[dict[str, Any]] = []
    story_count = 0
    covered: set[int] = set()
    for handle, group in sorted(by_channel.items(), key=lambda kv: kv[1]["title"]):
        stories = []
        for post in group["posts"]:
            if story_count >= max_stories:
                break
            text = post.get("text") or ""
            stories.append({
                "type": "longform" if len(text) > 600 else "event",
                "headline": _headline(text),
                "post_ids": [post["id"]],
                "external": post["links_list"][0] if post["links_list"] else None,
            })
            story_count += 1
            covered.add(post["id"])
        if stories:
            sections.append({"title": group["title"], "stories": stories})
    # Posts beyond the cap are dropped by the loop above; the sweep keeps the
    # page's coverage promise intact.
    sweep = _sweep_leftovers(candidates, covered)
    if sweep:
        sections.append(sweep)
    return {"title": None, "sections": sections}


def format_body_md(render: dict[str, Any], posts_by_id: dict[int, dict[str, Any]]) -> str:
    """The flat Telegram-style text: title, bold section headers, one block per
    story with a 'reported by' source line. Stored as digests.body_md for
    audit; the page renders from render_json instead."""
    lines = [render.get("title") or "Дайджест", ""]
    for section in render.get("sections", []):
        lines.append(f"**{section['title']}**")
        lines.append("")
        for story in section["stories"]:
            emoji = TYPE_LABELS.get(story["type"], "📰")
            lines.append(f"• {emoji} {story['headline']}")
            sources = ", ".join(
                f"[{posts_by_id[pid]['title']}](https://t.me/{posts_by_id[pid]['handle']}/{posts_by_id[pid]['msg_id']})"
                for pid in story["post_ids"] if pid in posts_by_id
            )
            if sources:
                lines.append(f"reported by: {sources}")
            if story.get("external"):
                lines.append(f"→ {story['external']}")
            lines.append("")
    return "\n".join(lines).strip() + "\n"


# ---------------------------------------------------------------- driver

def generate(*, run_date: str | None = None, dry_run: bool = False,
             no_llm: bool = False, config: Config | None = None) -> dict[str, Any]:
    """Select, render and store one day's digest.

    `dry_run` returns the selection audit and writes nothing. `no_llm` forces
    the deterministic render. A quiet day still writes a row: it records that
    the day ran, which is what stops the scheduler from retrying all evening.
    """
    config = config or load_config()
    settings = load_settings(config)
    run_date = run_date or today_run_date()
    if not RUN_DATE_RE.match(run_date):
        raise ValueError(f"run_date must be YYYY-MM-DD, got {run_date!r}")
    start, end = window_bounds(run_date, settings.hour)
    candidates = select_posts(start, end, settings.keywords,
                              max_per_channel=settings.max_per_channel,
                              max_total=settings.max_nonstarred_total)

    if dry_run:
        channels: dict[str, dict[str, Any]] = {}
        for post in candidates:
            audit = channels.setdefault(
                post["handle"], {"title": post["title"], "starred": bool(post["starred"]), "selected": 0})
            audit["selected"] += 1
        reasons: dict[str, int] = {}
        for post in candidates:
            reasons[post["reason"]] = reasons.get(post["reason"], 0) + 1
        return {
            "run_date": run_date, "window": (start, end), "count": len(candidates),
            "channels": channels, "reasons": reasons,
            "posts": [
                {"id": p["id"], "reason": p["reason"], "date": p["date"],
                 "handle": p["handle"], "views": p.get("views"),
                 "text": (p.get("text") or "").strip()[:80]}
                for p in candidates
            ],
        }

    used_llm = False
    llm_error: str | None = None
    model_config = llm_config(config, settings)
    if no_llm or model_config is None or not candidates:
        raw = fallback_render(candidates, settings.max_stories)
    else:
        try:
            raw = render_with_llm(candidates, config=model_config, settings=settings)
            used_llm = True
        except llm.LLMError as exc:
            # The digest must exist even when the model does not answer. The
            # error is kept on the render so the settings page can say why
            # a day came out unclustered.
            llm_error = str(exc)[:300]
            raw = fallback_render(candidates, settings.max_stories)

    render = {
        "title": raw.get("title") or _default_title(run_date),
        "sections": raw["sections"],
        "model": (model_config.llm_model if used_llm else "empty" if not candidates
                  else "off" if settings.provider == "none" else "fallback"),
        "provider": settings.provider if used_llm else None,
        "llm_error": llm_error,
        "generated_at": db.utcnow(),
        "story_count": sum(len(s["stories"]) for s in raw["sections"]),
        "post_count": len(candidates),
        "channel_count": len({p["handle"] for p in candidates}),
    }
    if not candidates:
        body_md = render["title"] + "\n\nЗа сутки нечего показать.\n"
    else:
        body_md = format_body_md(render, {p["id"]: p for p in candidates})

    digest_id = db.save_digest(
        run_date,
        items=[(p["id"], p["reason"]) for p in candidates],
        body_md=body_md, render_json=render,
        channel_count=render["channel_count"], post_count=len(candidates),
    )
    return {
        "digest_id": digest_id, "run_date": run_date, "window": (start, end),
        "posts": len(candidates), "stories": render["story_count"],
        "channels": render["channel_count"], "model": render["model"], "llm": used_llm,
    }
