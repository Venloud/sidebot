# AGENTS.md — SideBot contributor instructions

This repository powers **SideBot** for **The 509**, a Haitian gaming/hangout Discord community.

## Product priorities

SideBot replaces overlapping third-party bots with one coherent 509-branded bot.

Primary responsibilities:
1. Resource commands (/anime, /movies, /football, etc.)
2. XP, ranks, leaderboard and visual rank cards
3. 509 member badge and special accolades
4. Free-game notifications
5. One-time secret voice access
6. Self-promotion/social profile memory and live notifications
7. Moderation/server utilities actually used by the server

Do not rebuild features that already exist without checking SideBot/bot.py and README.md first.

## Rank system

Current rank order and thresholds:
- NPC — 0 XP
- Random — 100 XP
- Side Character — 350 XP
- Regular — 800 XP
- Main Character — 1600 XP
- Certified — 3000 XP
- GOAT — 5500 XP
- Himothy — 10000 XP

Do not rename or rebalance these without explicit owner approval.

Current XP award rule: 10 XP per eligible server message, at most once every 60 seconds per member.

## Badge philosophy

Every member displays the universal **🇭🇹 The 509** badge in SideBot badge/profile output.

Special badges are intentionally rare and separate from rank progression. Do not create a large automatic accolade ladder.

## Secret Vault contract

Expected workflow:

/vault code
→ grant Secret Access
→ hidden voice channel becomes visible
→ member joins
→ member leaves/switches/disconnects
→ role is removed
→ code is required again

Unused access expires after 5 minutes.

Never log or store plaintext Vault passwords. Persist only salted password hashes.

## Resource links

Do not invent URLs.

Owner-approved resources are stored in SideBot/resource_links.json and can be edited by moderators. Only HTTPS URLs are accepted.

When adding a resource category, update RESOURCE_CATEGORIES, prefix registration, slash registration, help/list output, and README.

## Custom commands and AI routing

The bot includes restricted Dyno-style custom commands and normal SideBot commands.

Commands are detected from nextcord's registry. When adding a prefix command, also add it to HELP_SECTIONS (a test checks this), and to DM_COMMANDS if it works in DMs.

Use per_user / per_guild for cooldowns, never commands.BucketType: nextcord 3.2 raises TypeError for it. Change command output in the before_invoke hook, not on_command, which only gets a copy of the context.

Prefer slash commands for member-facing features while retaining legacy prefixes for compatibility unless explicitly removed.

Do not add eval, shell execution, arbitrary bot-command execution, or unrestricted templating to custom commands.

## Discord permissions

Do not use Administrator permission.

Use only specific permissions needed by implemented features. The SideBot role must be above every role it creates, assigns, removes, or repairs.

## Privileged intents

The bot currently expects:
- Message Content
- Server Members
- Presence

These must be enabled in the Discord Developer Portal while the code depends on them.

## Persistent state

Runtime state includes live announcements, member profiles, social links, XP, day-one access, free-game IDs, resource links, custom commands, message counts, badges, and Vault configuration.

GitHub Actions cache is **not durable storage**.

For production, migrate runtime state to persistent SQLite/PostgreSQL or equivalent.

## Hosting

GitHub Actions is suitable for testing, not dependable 24/7 Discord hosting.

Production should use an always-on host/container/VPS with persistent storage. The Flask monitor respects PORT when provided.

## Security

Never commit bot tokens, API secrets, dashboard passwords, session secrets, or Vault passwords.

Never log message text, AI prompts or DM/password payloads. The repository is public, so workflow logs are public too.

Server-wide edits (welcome wipe, topics, shared links) must check is_home_guild: SideBot can be invited to other servers.

## Before merging

Merging to main deploys to the running bot within about a minute.

1. Compile Python and run `python -m pytest tests`.
2. Verify command and slash-command registration.
3. Check for accidental duplicate event handlers.
4. Check role hierarchy assumptions.
5. Check Discord message-size limits.
6. Verify runtime state persistence/ignore rules.
7. Test affected flows in a real test server when possible.


## Equippable rank badge contract

The member's real XP rank and their equipped display badge are different concepts.

- The large rank-card badge must always represent the member's real XP rank.
- A member may equip any numbered rank badge from 1 through their highest unlocked rank.
- Never allow equipping a future/higher rank.
- If saved equipment data is invalid, fall back to the member's current rank.
- The equipped badge is decorative and appears next to the member's name on SideBot's profile/rank card.
- Do not claim SideBot can modify a user's native Discord account badge area. Native role icons are a separate Discord feature.
- Keep equipped selections persisted independently from special accolade grants.


## Native Discord role-icon contract

SideBot supports two badge surfaces:

1. SideBot-generated profile/rank cards, which work everywhere.
2. Native Discord role icons, which require Discord Server Boost Level 2.

Native role icons use dedicated permission-free roles named `Badge | <Rank>`. They are decorative and must remain separate from the actual XP roles named `Rank | <Rank>`.

Rules:
- A member may have only one `Badge | ...` role at a time.
- The selected badge must never exceed that member's highest XP-unlocked rank.
- Changing `/equipbadge` should update both persisted equipment state and the native badge role when available.
- Rank promotion must not overwrite a lower badge the member deliberately equipped.
- If no equipment choice exists, default to the member's actual current rank.
- Use the exact PNGs in `SideBot/assets/rank/badges/` for uploaded role icons.
- Role icon payloads must be static 64x64 PNGs under 256 KB.
- Never grant permissions to decorative badge roles.
- Do not claim all role icons are visible beside a username; Discord shows only the highest icon-bearing role there.
- If another higher role has an icon, it can override the SideBot badge.
- Never require Administrator; Manage Roles is sufficient for setup/sync.
