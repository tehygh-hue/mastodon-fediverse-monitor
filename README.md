# Mastodon Scraper — Hashtags, Accounts, Trends & Fediverse Monitor

Extract **public Mastodon / Fediverse posts** from one or many Mastodon-compatible servers — by hashtag, account, trending, or instance timeline — in one clean, unified JSON schema. No login, no cookies, no API key: it only calls the official public Mastodon REST API.

Mastodon is the largest open social network (mastodon.social alone reports ~300k monthly active users; its instance directory lists 120k+ federated domains). Its API is open by design, which makes it the most stable and lowest-maintenance social data source on the web — and this Actor packages it for people who just want clean data.

## What you can do with it

- **Social listening & brand monitoring** — track hashtags (#ai, #climate, #bitcoin …) across several instances and get only new posts on each scheduled run.
- **Influencer & creator research** — pull an account's latest posts with followers, boosts, favourites and media, then sort by engagement.
- **OSINT / research datasets** — build JSON/CSV datasets of public discourse for NLP, AI training or trend analysis.
- **Trend tracking** — capture what each instance is trending right now.
- **Multi-server coverage** — Fediverse content is fragmented by design. Give it 2–5 instances and it de-duplicates posts by their global ActivityPub URI, so you never get the same post twice.
- **Incremental monitoring** — turn on `onlyNew` and schedule the Actor daily; it remembers every post URI it has already delivered (in a named key-value store) and pushes only fresh posts.

## Sources (all official, public, no auth)

| Source | Endpoint | Notes |
| --- | --- | --- |
| Hashtag timeline | `/api/v1/timelines/tag/{hashtag}` | Federated: includes remote posts known to the instance |
| Account statuses | `/api/v1/accounts/lookup` → `/api/v1/accounts/{id}/statuses` | `user` or `user@server.tld` |
| Trending posts | `/api/v1/trends/statuses` | Up to 20 per instance |
| Public timeline | `/api/v1/timelines/public` | Local or federated; some servers (e.g. mastodon.social) require a login for this endpoint — the Actor logs it and continues with the other sources |

## Input example

```json
{
  "hashtags": ["ai", "python"],
  "accounts": ["Gargron@mastodon.social"],
  "instances": ["mastodon.social", "fosstodon.org"],
  "includeTrending": true,
  "maxItemsPerSource": 40,
  "languages": ["en"],
  "minFavourites": 5,
  "onlyWithMedia": false,
  "onlyNew": false
}
```

| Field | Type | Description |
| --- | --- | --- |
| `hashtags` | string[] | Hashtags without `#`. Queried on every instance in `instances`. |
| `accounts` | string[] | `user` (looked up on each instance) or `user@server.tld` (looked up on that server). |
| `instances` | string[] | Mastodon-compatible servers (default `mastodon.social`). |
| `includeTrending` | boolean | Add each instance's trending posts. |
| `includePublicTimeline` | boolean | Add each instance's public timeline. |
| `localTimelineOnly` | boolean | Public timeline: local posts only (default true). |
| `maxItemsPerSource` | integer | Posts per hashtag / account / timeline before filters (1–400). |
| `languages` | string[] | Keep only these ISO 639-1 languages (e.g. `en`, `de`, `ja`). |
| `minFavourites`, `minReblogs`, `minReplies` | integer | Engagement filters. |
| `onlyWithMedia` | boolean | Keep posts with at least one attachment. |
| `includeReplies`, `includeBoosts` | boolean | Keep replies / boosts. |
| `excludeBots` | boolean | Drop posts from bot accounts. |
| `since` | string | ISO 8601 date/time — keep posts created on or after it. |
| `onlyNew` | boolean | Incremental mode: only posts not delivered by a previous run. |
| `requestDelaySecs` | number | Delay between API calls (default 0.35 s; HTTP 429/5xx are retried with back-off). |

## Output

Every post is one dataset item. Export as JSON, CSV, Excel or HTML.

```json
{
  "id": "117818841954341776",
  "uri": "https://mastodon.social/users/Gargron/statuses/117818841954341776",
  "url": "https://mastodon.social/@Gargron/117818841954341776",
  "created_at": "2026-12-20T13:20:56.978Z",
  "edited_at": null,
  "language": "en",
  "visibility": "public",
  "sensitive": false,
  "spoiler_text": "",
  "text": "Somehow it's been a year since I stepped down. How time flies.",
  "html": "<p>Somehow it&#39;s been a year since I stepped down. How time flies.</p>",
  "source_type": "account",
  "source_value": "Gargron@mastodon.social",
  "source_instance": "mastodon.social",
  "author": {
    "id": "1",
    "acct": "Gargron",
    "username": "Gargron",
    "display_name": "Eugen Rochko",
    "url": "https://mastodon.social/@Gargron",
    "followers_count": 382380,
    "following_count": 773,
    "statuses_count": 83155,
    "bot": false,
    "created_at": "2016-03-16T00:00:00.000Z"
  },
  "tags": [],
  "mentions": [],
  "media": [],
  "links": [],
  "stats": { "replies": 12, "reblogs": 37, "favourites": 164, "quotes": 1 },
  "is_reply": false,
  "is_boost": false,
  "boosted_by": null,
  "boosted_at": null,
  "collected_at": "2026-12-22T08:21:09Z"
}
```

Boosts are unwrapped: the original post is emitted with `is_boost: true`, `boosted_by` and `boosted_at`. Cross-instance duplicates are removed by `uri`.

## Tips

- **Wider reach:** pass 3–5 instances. Hashtag timelines are federated, but trending and public timelines are per-instance, and some remote posts are only visible through the server that hosts them.
- **Monitoring:** schedule the Actor (e.g. every hour), set `onlyNew: true` and add a webhook or an integration (Google Sheets, Slack, n8n, Make …) on the dataset.
- **Cost control:** `maxItemsPerSource` caps what is fetched before filters, so a small value (e.g. 20–40) keeps runs cheap.
- **Politeness:** the Actor pauses `requestDelaySecs` between calls and backs off automatically on HTTP 429/5xx.

## Limitations

- Only public data that the public API exposes without authentication (hashtags, accounts, trends, public timelines). Mastodon's full-text search endpoint requires a user token, so it is not used.
- A few servers (including mastodon.social) disable anonymous access to their public timeline; that source is skipped with a warning and all other sources still work.
- Private, followers-only, and direct messages are never accessible.

## Pricing

Pay-per-result — you are charged per post saved to the dataset (see the Pricing tab on this Actor's page). Each record is de-duplicated, so you never pay twice for the same post.
