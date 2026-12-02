#!/usr/bin/env bash
# Mirror the wiki source into a GitHub wiki repository and push it.
# Usage: scripts/publish_wiki.sh <source-dir> <wiki-remote-url>
# The source dir replaces the wiki's content: edits made in the GitHub UI are
# overwritten by the next run.
set -euo pipefail

[ $# -eq 2 ] || { echo "usage: $0 <source-dir> <wiki-remote-url>" >&2; exit 2; }
scripts="$(cd "$(dirname "$0")" && pwd)"
src="$(cd "$1" && pwd)"
remote="$2"
[ -f "$src/Home.md" ] || { echo "error: $1/Home.md not found, is it the wiki source?" >&2; exit 1; }

sha="$(git -C "$src" rev-parse --short=7 HEAD 2>/dev/null || echo unknown)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

git clone --quiet --depth 1 "$remote" "$work/wiki"
if ! git -C "$work/wiki" rev-parse --verify --quiet HEAD >/dev/null; then
  # A wiki without commits: start the branch GitHub serves.
  rm -rf "$work/wiki"
  git init --quiet "$work/wiki"
  git -C "$work/wiki" symbolic-ref HEAD refs/heads/master
  git -C "$work/wiki" remote add origin "$remote"
fi

find "$work/wiki" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
cp -R "$src/." "$work/wiki/"

py=""
for c in python3 python py; do
  if command -v "$c" >/dev/null && "$c" -c "pass" 2>/dev/null; then py="$c"; break; fi
done
"$py" "$scripts/wiki_pager.py" "$work/wiki"

# GitHub wiki links name the page, without .md. Image and absolute links stay.
for f in "$work"/wiki/*.md; do
  sed -E 's/\]\(([A-Za-z0-9_-]+)\.md(#[^)]*)?\)/](\1\2)/g' "$f" > "$f.tmp"
  mv "$f.tmp" "$f"
done

git -C "$work/wiki" add -A
if git -C "$work/wiki" diff --cached --quiet; then
  echo "wiki is already up to date"
  exit 0
fi
git -C "$work/wiki" -c user.name='github-actions[bot]' \
  -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
  -c commit.gpgsign=false commit --quiet -m "Sync wiki from $sha"
git -C "$work/wiki" push --quiet origin HEAD
echo "published wiki from $sha"
