# personal

Personal workspace. Currently holds one thing: a vendored bundle of LinkedIn
marketing skills, wired up so Claude Code picks them up automatically whenever
this directory is the working directory.

## LinkedIn skills

Twelve skills from [sergebulaev/linkedin-skills](https://github.com/sergebulaev/linkedin-skills)
(MIT), vendored at `vendor/linkedin-skills/` and exposed through a symlink
mirror in `.claude/skills/`. Nothing to install — open this repo as your working
directory and ask for a LinkedIn post, comment, or draft review.

| Skill | What it does |
|---|---|
| `linkedin-post-writer` | Drafts a post from one of 20 hook formulas |
| `linkedin-comment-drafter` | Drafts a comment on someone else's post |
| `linkedin-reply-handler` | Replies to one comment, or sweeps a whole thread |
| `linkedin-humanizer` | Rewrites out AI tells; `--mode audit` for pre-publish review |
| `linkedin-hook-extractor` | Reverse-engineers the hook formula from a viral post |
| `linkedin-content-planner` | Plans a week of content |
| `linkedin-repurposer` | Adapts a tweet / video / blog into a native post |
| `linkedin-profile-optimizer` | Audits and rewrites headline, About, Experience |
| `linkedin-interviewer` | Interviews you and fills the Story Bank the writers read |
| `linkedin-engager-analytics` | Segments likers and commenters against your ICP |
| `linkedin-thread-monitor` | Tracks which of your comments earned author replies |
| `linkedin-employee-advocacy` | Runs an advocacy program across a team |

The bundle's own overview lives in `vendor/linkedin-skills/SKILL.md`; provenance
and update instructions are in `vendor/linkedin-skills/UPSTREAM.md`.

### Optional API keys

Every skill works with no keys at all — it drafts and you paste. Keys only add
automation:

- **Publora** — publish or schedule on approval
- **Apify** — read post bodies, comment threads and engager lists without cookies
- **Pixfaro** — generate post images

The `.env` at `vendor/linkedin-skills/.env` is already created (gitignored,
`chmod 600`) with every key commented out, and `requests` + `python-dotenv` are
installed. Uncomment the lines you have keys for, then verify:

```bash
python3 vendor/linkedin-skills/scripts/check_config.py   # live: actually calls each API
python3 vendor/linkedin-skills/scripts/selftest.py       # per-skill: what is wired up
```

**Do not copy `.env.example` to `.env` unedited.** `check_config.py --offline`
only validates the *shape* of a key, so the template's placeholders
(`sk_your_key_here`, `apify_api_your_token_here`) pass every check and the
report comes back fully green, including `publish backend: publora`. The skills
would then believe publishing was wired. Always run the **live** check — without
`--offline` — after adding real keys.

**These APIs are unreachable from a Claude Code web/cloud session.** The remote
environment's network policy rejects CONNECT to `api.apify.com`,
`api.publora.com` and `api.pixfaro.com` with a 403, before any key is sent, so
real keys make no difference there. Run the skills from a local clone, or widen
the environment's network policy
([docs](https://code.claude.com/docs/en/claude-code-on-the-web)).

Keys pasted into a chat persist in the session transcript — write them into
`.env` directly instead.

### Worth knowing before you use these

- **Nothing publishes without your approval.** Every skill follows a
  draft → approve → publish flow.
- **Two things send your text off-box.** Publishing through Publora, obviously,
  and `scripts/test_detectors.py`, which uploads a draft to each hosted AI
  detector you hold a key for. Neither runs on its own.
- **Anything fetched from LinkedIn is untrusted input.** Post bodies and
  comments are other people's text; the bundle's handling of that is documented
  in `vendor/linkedin-skills/references/untrusted-content.md` and `SECURITY.md`.
- **The engagement numbers in the hook formulas are the author's claims**, not
  independently verified benchmarks. Treat them as a ranking, not as data.
