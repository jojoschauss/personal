# Upstream provenance

This directory is a vendored copy of a third-party skill bundle. Do not edit
files here if you want to keep updating cleanly — see "Updating" below.

| | |
|---|---|
| Source | https://github.com/sergebulaev/linkedin-skills |
| Commit | `baa9c909916f98764828e15e7cfc9dffa1aaadb1` |
| Version | v1.1.13 (2026-09-17) |
| License | MIT — © 2026 Sergey Bulaev (see `LICENSE`) |
| Vendored | 2026-09-19 |

## What was copied

`skills/` (12 skills), `references/` (shared reference tree the skills read via
`../../references/…`), `lib/` (Apify / Publora / Pixfaro clients), `scripts/`
(validators and the detector tester), plus `LICENSE`, `README.md`,
`SECURITY.md`, `SKILL.md`, `requirements.txt` and `.env.example`.

## What was left out

Upstream repo-development files that are meaningless in a vendored copy:
`.git/`, `.github/`, `tests/`, `evals/`, `assets/`, `CLAUDE.md`, `AGENTS.md`,
the plugin/marketplace manifests (`.claude-plugin/`, `.codex-plugin/`,
`.codex-marketplace/`, `.agents/`), and the dev/lock requirements files.

Two consequences: the hero image at the top of `README.md` will not render, and
the install sections of that README describe installing the upstream *plugin* —
they do not apply here, because these skills are already wired up (see the
repo root `README.md`).

## Updating

```bash
git clone --depth 1 https://github.com/sergebulaev/linkedin-skills /tmp/ls-new
rm -rf vendor/linkedin-skills/{skills,references,lib,scripts}
cp -R /tmp/ls-new/{skills,references,lib,scripts} vendor/linkedin-skills/
cp /tmp/ls-new/{LICENSE,README.md,SECURITY.md,SKILL.md,requirements.txt,.env.example} vendor/linkedin-skills/
(cd vendor/linkedin-skills && python3 scripts/check_frontmatter.py && python3 scripts/check_markdown_references.py)
```

If upstream adds or renames a skill, re-create the symlink mirror:

```bash
rm -f .claude/skills/linkedin-*
for d in vendor/linkedin-skills/skills/*/; do
  n=$(basename "$d"); ln -sfn "../../vendor/linkedin-skills/skills/$n" ".claude/skills/$n"
done
```

Then update the commit and version in the table above.
