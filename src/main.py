"""Mastodon Scraper — Hashtags, Accounts, Trends & Fediverse Monitor.

Collects public Mastodon / Fediverse posts through the official, public
Mastodon REST API (no login, no cookies, no API key):

  * hashtag timeline      /api/v1/timelines/tag/{hashtag}
  * account statuses      /api/v1/accounts/lookup + /api/v1/accounts/{id}/statuses
  * trending posts        /api/v1/trends/statuses
  * public timeline       /api/v1/timelines/public

Multiple Mastodon-compatible instances can be queried in one run; results are
de-duplicated by ActivityPub URI, filtered, normalized and written to the
default dataset. With `onlyNew` enabled the Actor remembers what it has already
delivered and emits only fresh posts on subsequent scheduled runs.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import os
import re
from datetime import datetime, timezone
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx
from apify import Actor

USER_AGENT = "apify-mastodon-fediverse-scraper/0.1 (+https://apify.com)"
DEFAULT_INSTANCE = "mastodon.social"
MAX_PER_PAGE = 40  # Mastodon API maximum for timeline endpoints
TRENDING_LIMIT = 20  # Mastodon API maximum for /trends/statuses
STATE_KEY = "MASTODON_SCRAPER_STATE"
STATE_STORE_NAME = "mastodon-monitor-state"  # named (global) store -> survives between runs
MAX_SEEN_URIS = 20000
RETRY_ATTEMPTS = 4

# Apify pay-per-event: when the Actor is configured with a custom PPE event named in
# PPE_EVENT_NAME, every pushed dataset item is billed under that event. Synthetic
# Apify events (apify-*) such as apify-default-dataset-item are charged automatically
# by the SDK and must NOT be passed as charged_event_name (the SDK raises ValueError).
_PPE_ENV = (os.environ.get("PPE_EVENT_NAME") or "").strip()
PPE_EVENT_NAME = _PPE_ENV if _PPE_ENV and not _PPE_ENV.startswith("apify-") else None

_BR_RE = re.compile(r"<\s*br\s*/?\s*>", re.IGNORECASE)
_BLOCK_END_RE = re.compile(r"</\s*(p|div|li|blockquote|h[1-6])\s*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_HREF_RE = re.compile(r'href="([^"]+)"', re.IGNORECASE)
_TAG_URL_RE = re.compile(r"/tags/|/tag/", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def html_to_text(html: str) -> str:
    """Convert a Mastodon status body (HTML) to readable plain text."""
    if not html:
        return ""
    text = _BR_RE.sub("\n", html)
    text = _BLOCK_END_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html_lib.unescape(text)
    # collapse 3+ newlines, trim trailing spaces on each line
    lines = [ln.rstrip() for ln in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def extract_links(html: str, card_url: str | None) -> list[str]:
    """Collect external links from the status HTML and its link card."""
    links: list[str] = []
    for href in _HREF_RE.findall(html or ""):
        href = html_lib.unescape(href)
        if not href.startswith(("http://", "https://")):
            continue
        if _TAG_URL_RE.search(href):
            continue
        path = httpx.URL(href).path
        if path.startswith("/@"):  # mention profile link, not an external link
            continue
        if href not in links:
            links.append(href)
    if card_url and card_url.startswith(("http://", "https://")) and card_url not in links:
        links.insert(0, card_url)
    return links


def clean_instance(value: str) -> str:
    """Accept 'mastodon.social', 'https://mastodon.social/', 'Mastodon.Social' -> host."""
    value = (value or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    host = (httpx.URL(value).host or "").lower().strip("/")
    if not host or "." not in host or any(c in host for c in " \t@/"):
        return ""
    return host


def normalize_since(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        try:
            dt = datetime.strptime(raw, "%Y-%m-%d")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_input(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw or {}

    def _list(key: str) -> list[str]:
        val = raw.get(key) or []
        if isinstance(val, str):
            val = [v for v in re.split(r"[,\n]", val)]
        out: list[str] = []
        for v in val:
            if v is None:
                continue
            s = str(v).strip()
            if s and s not in out:
                out.append(s)
        return out

    instances: list[str] = []
    for inst in _list("instances"):
        c = clean_instance(inst)
        if c and c not in instances:
            instances.append(c)
    if not instances:
        instances = [DEFAULT_INSTANCE]

    hashtags = []
    for tag in _list("hashtags"):
        tag = tag.strip().lstrip("#").strip()
        if tag and tag not in hashtags:
            hashtags.append(tag)

    accounts = [a.strip().lstrip("@").strip() for a in _list("accounts") if a.strip().lstrip("@").strip()]

    languages = []
    for lang in _list("languages"):
        lang = lang.strip().lower().split("-")[0].split("_")[0]
        if lang and lang not in languages:
            languages.append(lang)

    def _int(key: str, default: int, lo: int, hi: int | None = None) -> int:
        try:
            val = int(raw.get(key, default))
        except (TypeError, ValueError):
            val = default
        val = max(lo, val)
        if hi is not None:
            val = min(hi, val)
        return val

    try:
        delay = float(raw.get("requestDelaySecs", 0.35))
    except (TypeError, ValueError):
        delay = 0.35
    delay = min(10.0, max(0.0, delay))

    return {
        "hashtags": hashtags,
        "accounts": accounts,
        "instances": instances,
        "includeTrending": bool(raw.get("includeTrending", False)),
        "includePublicTimeline": bool(raw.get("includePublicTimeline", False)),
        "localTimelineOnly": bool(raw.get("localTimelineOnly", True)),
        "maxItemsPerSource": _int("maxItemsPerSource", 40, 1, 400),
        "languages": languages,
        "minFavourites": _int("minFavourites", 0, 0),
        "minReblogs": _int("minReblogs", 0, 0),
        "minReplies": _int("minReplies", 0, 0),
        "onlyWithMedia": bool(raw.get("onlyWithMedia", False)),
        "includeReplies": bool(raw.get("includeReplies", True)),
        "includeBoosts": bool(raw.get("includeBoosts", True)),
        "excludeBots": bool(raw.get("excludeBots", False)),
        "since": normalize_since(raw.get("since")),
        "onlyNew": bool(raw.get("onlyNew", False)),
        "requestDelaySecs": delay,
    }


def normalize_status(
    raw: dict[str, Any],
    source_type: str,
    source_value: str,
    source_instance: str,
    collected_at: str,
) -> dict[str, Any] | None:
    """Turn a Mastodon Status JSON object into one flat, stable record."""
    if not isinstance(raw, dict) or "id" not in raw:
        return None

    boosted_by = None
    boosted_at = None
    status = raw
    if isinstance(raw.get("reblog"), dict) and raw["reblog"].get("id"):
        topped = raw["reblog"]
        acct = (raw.get("account") or {}).get("acct")
        boosted_by = acct
        boosted_at = raw.get("created_at")
        status = topped

    account = status.get("account") or {}
    uri = status.get("uri") or ""
    if not uri:
        # Non-federated local status: build a stable key from instance + id
        uri = f"https://{source_instance}/users/{account.get('acct', 'unknown')}/statuses/{status.get('id')}"

    media = []
    for m in status.get("media_attachments") or []:
        if not isinstance(m, dict):
            continue
        media.append(
            {
                "type": m.get("type"),
                "url": m.get("url") or m.get("remote_url"),
                "preview_url": m.get("preview_url"),
                "description": m.get("description"),
            }
        )

    tags = []
    for t in status.get("tags") or []:
        if isinstance(t, dict) and t.get("name") and t["name"] not in tags:
            tags.append(t["name"])

    mentions = []
    for mn in status.get("mentions") or []:
        if isinstance(mn, dict) and mn.get("acct") and mn["acct"] not in mentions:
            mentions.append(mn["acct"])

    content_html = status.get("content") or ""
    card = status.get("card") or {}

    return {
        "id": str(status.get("id")),
        "uri": uri,
        "url": status.get("url") or "",
        "created_at": status.get("created_at"),
        "edited_at": status.get("edited_at"),
        "language": status.get("language"),
        "visibility": status.get("visibility"),
        "sensitive": bool(status.get("sensitive", False)),
        "spoiler_text": status.get("spoiler_text") or "",
        "text": html_to_text(content_html),
        "html": content_html,
        "source_type": source_type,
        "source_value": source_value,
        "source_instance": source_instance,
        "author": {
            "id": str(account.get("id") or ""),
            "acct": account.get("acct") or "",
            "username": account.get("username") or "",
            "display_name": account.get("display_name") or "",
            "url": account.get("url") or "",
            "followers_count": int(account.get("followers_count") or 0),
            "following_count": int(account.get("following_count") or 0),
            "statuses_count": int(account.get("statuses_count") or 0),
            "bot": bool(account.get("bot", False)),
            "created_at": account.get("created_at"),
        },
        "tags": tags,
        "mentions": mentions,
        "media": media,
        "links": extract_links(content_html, card.get("url") if isinstance(card, dict) else None),
        "stats": {
            "replies": int(status.get("replies_count") or 0),
            "reblogs": int(status.get("reblogs_count") or 0),
            "favourites": int(status.get("favourites_count") or 0),
            "quotes": int(status.get("quotes_count") or 0),
        },
        "is_reply": bool(status.get("in_reply_to_id")),
        "is_boost": boosted_by is not None,
        "boosted_by": boosted_by,
        "boosted_at": boosted_at,
        "collected_at": collected_at,
    }


def passes_filters(item: dict[str, Any], cfg: dict[str, Any], created: datetime | None) -> bool:
    if not cfg["includeReplies"] and item["is_reply"]:
        return False
    if not cfg["includeBoosts"] and item["is_boost"]:
        return False
    if cfg["excludeBots"] and item["author"]["bot"]:
        return False
    if cfg["languages"]:
        lang = (item.get("language") or "").lower()
        if lang not in cfg["languages"]:
            return False
    if cfg["minFavourites"] and item["stats"]["favourites"] < cfg["minFavourites"]:
        return False
    if cfg["minReblogs"] and item["stats"]["reblogs"] < cfg["minReblogs"]:
        return False
    if cfg["minReplies"] and item["stats"]["replies"] < cfg["minReplies"]:
        return False
    if cfg["onlyWithMedia"] and not item["media"]:
        return False
    if cfg["since"] is not None and (created is None or created < cfg["since"]):
        return False
    return True


# --------------------------------------------------------------------------- #
# Mastodon API client (public endpoints only, polite backoff)
# --------------------------------------------------------------------------- #
class MastodonClient:
    def __init__(self, delay: float) -> None:
        self._delay = delay
        self._client = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=True,
            timeout=httpx.Timeout(30.0, connect=15.0),
        )
        self.requests = 0
        self.errors = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _sleep(self) -> None:
        if self._delay > 0:
            await asyncio.sleep(self._delay)

    async def get(self, instance: str, path: str, params: dict[str, Any] | None = None) -> Any | None:
        url = f"https://{instance}{path}"
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            try:
                resp = await self._client.get(url, params=params or {})
            except httpx.HTTPError as exc:
                self.errors += 1
                Actor.log.warning(f"request error {url}: {exc!r} (attempt {attempt}/{RETRY_ATTEMPTS})")
                await asyncio.sleep(min(8.0, 1.5 * attempt))
                continue

            self.requests += 1
            await self._sleep()
            status = resp.status_code

            if status == 200:
                try:
                    return resp.json()
                except ValueError:
                    Actor.log.warning(f"non-JSON response from {url}")
                    self.errors += 1
                    return None

            if status == 429 or status >= 500:
                self.errors += 1
                retry_after = resp.headers.get("Retry-After")
                wait = None
                if retry_after:
                    try:
                        wait = float(retry_after)
                    except ValueError:
                        wait = None
                if wait is None:
                    wait = min(10.0, 2.0 * attempt)
                wait = min(30.0, max(1.0, wait))
                Actor.log.warning(f"HTTP {status} from {instance} — backing off {wait:.1f}s (attempt {attempt}/{RETRY_ATTEMPTS})")
                await asyncio.sleep(wait)
                continue

            # 4xx (not rate-limited): this source/instance is not usable
            self.errors += 1
            Actor.log.warning(f"HTTP {status} from {url} — skipping request")
            return None
        return None


# --------------------------------------------------------------------------- #
# harvesters (yield raw statuses with their source info)
# --------------------------------------------------------------------------- #
async def _paginate(
    client: MastodonClient,
    instance: str,
    path: str,
    base_params: dict[str, Any],
    max_items: int,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    max_id: str | None = None
    while len(collected) < max_items:
        want = min(MAX_PER_PAGE, max_items - len(collected))
        params = dict(base_params)
        params["limit"] = want
        if max_id:
            params["max_id"] = max_id
        page = await client.get(instance, path, params)
        if not isinstance(page, list) or not page:
            break
        page = [s for s in page if isinstance(s, dict) and s.get("id")]
        collected.extend(page)
        if len(page) < want:
            break
        next_max = str(page[-1]["id"])
        if next_max == max_id:
            break
        max_id = next_max
    return collected[:max_items]


async def harvest_hashtag(client: MastodonClient, instance: str, tag: str, max_items: int) -> list[dict[str, Any]]:
    path = f"/api/v1/timelines/tag/{quote(tag, safe='')}"
    return await _paginate(client, instance, path, {}, max_items)


async def harvest_account(client: MastodonClient, instance: str, acct: str, max_items: int) -> list[dict[str, Any]]:
    lookup_acct = acct
    if "@" not in acct:
        lookup_acct = f"{acct}@{instance}"
    acc = await client.get(instance, "/api/v1/accounts/lookup", {"acct": lookup_acct})
    if not isinstance(acc, dict) or not acc.get("id"):
        Actor.log.warning(f"account not found on {instance}: {acct}")
        return []
    return await _paginate(client, instance, f"/api/v1/accounts/{acc['id']}/statuses", {}, max_items)


async def harvest_trending(client: MastodonClient, instance: str, max_items: int) -> list[dict[str, Any]]:
    res = await client.get(instance, "/api/v1/trends/statuses", {"limit": min(TRENDING_LIMIT, max_items)})
    if not isinstance(res, list):
        return []
    return [s for s in res if isinstance(s, dict) and s.get("id")][:max_items]


async def harvest_public(client: MastodonClient, instance: str, max_items: int, local_only: bool) -> list[dict[str, Any]]:
    params = {"local": "true" if local_only else "false"}
    return await _paginate(client, instance, "/api/v1/timelines/public", params, max_items)


async def iter_sources(cfg: dict[str, Any], client: MastodonClient) -> AsyncIterator[tuple[str, str, str, list[dict[str, Any]]]]:
    """Yield (source_type, source_value, instance, raw_statuses) for every source."""
    max_items = cfg["maxItemsPerSource"]
    instances = cfg["instances"]

    for tag in cfg["hashtags"]:
        for inst in instances:
            raw = await harvest_hashtag(client, inst, tag, max_items)
            yield "hashtag", tag, inst, raw

    for acct in cfg["accounts"]:
        acct = acct.lstrip("@")
        if "@" in acct:
            username, domain = acct.split("@", 1)
            targets = [(clean_instance(domain) or domain, f"{username}@{domain}")]
        else:
            targets = [(inst, f"{acct}@{inst}") for inst in instances]
        for inst, lookup in targets:
            raw = await harvest_account(client, inst, lookup, max_items)
            yield "account", acct, inst, raw

    if cfg["includeTrending"]:
        for inst in instances:
            raw = await harvest_trending(client, inst, min(max_items, TRENDING_LIMIT))
            yield "trending", "trending", inst, raw

    if cfg["includePublicTimeline"]:
        for inst in instances:
            raw = await harvest_public(client, inst, max_items, cfg["localTimelineOnly"])
            yield "public_timeline", "local" if cfg["localTimelineOnly"] else "federated", inst, raw


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
async def main() -> None:
    async with Actor:
        cfg = parse_input(await Actor.get_input())
        Actor.log.info(
            "Starting Mastodon scrape: "
            f"hashtags={cfg['hashtags']} accounts={cfg['accounts']} instances={cfg['instances']} "
            f"trending={cfg['includeTrending']} public={cfg['includePublicTimeline']} "
            f"maxPerSource={cfg['maxItemsPerSource']} onlyNew={cfg['onlyNew']}"
        )

        state_store = await Actor.open_key_value_store(name=STATE_STORE_NAME) if cfg["onlyNew"] else None
        state = await state_store.get_value(STATE_KEY) if state_store else None
        state = state if isinstance(state, dict) else {}
        previously_seen: set[str] = set(state.get("seen_uris") or [])
        seen_this_run: set[str] = set()
        delivered_uris: list[str] = []

        collected_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        client = MastodonClient(cfg["requestDelaySecs"])
        stats = {"sources": 0, "raw": 0, "duplicates": 0, "filtered": 0, "already_seen": 0, "pushed": 0}
        errors_before = 0

        try:
            async for source_type, source_value, instance, raw_statuses in iter_sources(cfg, client):
                stats["sources"] += 1
                if not raw_statuses:
                    continue
                stats["raw"] += len(raw_statuses)
                batch: list[dict[str, Any]] = []
                for raw in raw_statuses:
                    item = normalize_status(raw, source_type, source_value, instance, collected_at)
                    if item is None:
                        continue
                    uri = item["uri"]
                    if uri in seen_this_run:
                        stats["duplicates"] += 1
                        continue
                    seen_this_run.add(uri)
                    if cfg["onlyNew"] and uri in previously_seen:
                        stats["already_seen"] += 1
                        continue
                    if not passes_filters(item, cfg, parse_dt(item["created_at"])):
                        stats["filtered"] += 1
                        continue
                    batch.append(item)
                    delivered_uris.append(uri)
                if batch:
                    stats["pushed"] += len(batch)
                    await Actor.push_data(batch, charged_event_name=PPE_EVENT_NAME)
                    Actor.log.info(f"pushed {len(batch)} posts from {source_type}:{source_value}@{instance}")
        finally:
            if errors_before == 0:
                errors_before = client.errors
            await client.aclose()

        if cfg["onlyNew"]:
            merged = list(state.get("seen_uris") or []) + delivered_uris
            # de-duplicate, keep the most recent MAX_SEEN_URIS
            deduped: list[str] = []
            for u in merged:
                if u not in deduped:
                    deduped.append(u)
            deduped = deduped[-MAX_SEEN_URIS:]
            await state_store.set_value(
                STATE_KEY,
                {
                    "seen_uris": deduped,
                    "last_run_at": collected_at,
                    "last_run_pushed": stats["pushed"],
                },
            )

        summary = {
            **stats,
            "api_requests": client.requests,
            "api_errors": client.errors,
            "instances": cfg["instances"],
            "collected_at": collected_at,
        }
        await Actor.set_value("SUMMARY", summary)
        Actor.log.info(f"Finished: {summary}")


if __name__ == "__main__":
    asyncio.run(main())
