"""Append Previous/Next links to every page listed in _Sidebar.md.

    python3 scripts/wiki_pager.py <dir>

GitHub wikis have no page navigation of their own. This runs on the copy that
is about to be published, never on the source in wiki/.
"""
import os
import re
import sys

root = sys.argv[1]
with open(os.path.join(root, "_Sidebar.md"), encoding="utf-8") as fh:
    pages = re.findall(r"^(?:- |\*\*)\[(.+?)\]\((.+?\.md)\)", fh.read(), re.M)

for i, (_, name) in enumerate(pages):
    links = []
    if i > 0:
        links.append("[← Previous: {}]({})".format(*pages[i - 1]))
    if i + 1 < len(pages):
        links.append("[Next: {} →]({})".format(*pages[i + 1]))
    with open(os.path.join(root, name), "a", encoding="utf-8", newline="\n") as fh:
        fh.write("\n---\n\n" + " | ".join(links) + "\n")
