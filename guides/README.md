# Guides

Each `<slug>.md` file here is one guide in the Trade Centar app's Guides tab, served by the API at
`GET /v1/guides` and `GET /v1/guides/<slug>`. The slug is the file name: lowercase letters, digits and
hyphens. This README is not served.

Start every guide with a front matter block, then write Markdown:

```markdown
---
title: The Bitcoin halving cycle: four stages explained
topic: Bitcoin
level: beginner
summary: One or two sentences shown in the list.
updated: 2026-12-15
featured: true
order: 10
---

Intro paragraph...

## First section
```

- `title` is required. `topic` groups guides into the app's filter chips, so reuse the same spelling.
- `level` is `beginner`, `intermediate` or `advanced`.
- `featured: true` puts a guide first; `order` sorts the rest (lower first), then the title.
- Read time is computed from the word count.

The API reads the folder on every request, so after `git pull` on the server a new or edited guide is
live without restarting anything. End each guide with the line
`*Educational content, not financial advice.*`
