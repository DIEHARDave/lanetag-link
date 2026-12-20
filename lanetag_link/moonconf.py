"""Reading and editing Moonraker's config files as text.

Moonraker reads moonraker.conf and every file pulled in by an
``[include ...]`` section, in order, as if they were one file: an include
is read where its section stands, and an option set later wins over the same
option set earlier (a section may repeat across files, not inside one).
This module follows those rules (Moonraker's confighelper.py ``_parse_file``)
so Link can tell what Moonraker will end up with before it writes anything.

Files are edited as text, never re-written from a parser, so comments and
layout stay as the user left them.
"""

from __future__ import annotations

import fnmatch
import posixpath
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

SECTION_RE = re.compile(r"^\[([^]]+)\]")
INLINE_COMMENT_RE = re.compile(r" +[#;]")
AUTH = "authorization"


def _clean(line: str) -> str:
    """A line as Moonraker sees it: tabs expanded, inline comment cut."""
    line = line.expandtabs(4)
    m = INLINE_COMMENT_RE.search(line)
    if m:
        line = line[: m.start()]
    return line.rstrip("\r\n").rstrip()


def _is_skipped(raw: str) -> bool:
    s = raw.strip()
    return not s or s[0] in "#;"


@dataclass
class OptionBlock:
    """One option inside a section: its lines in the file."""

    section: str
    name: str
    first: int  # line index of "name: value"
    last: int  # line index of the last value line (inclusive)
    indent: int  # indent of the option line
    value_indent: Optional[int]  # indent of the continuation lines, if any
    values: List[str]


@dataclass
class Section:
    name: str
    header: int  # line index of "[name]"
    end: int  # line index after the section's last line
    options: Dict[str, OptionBlock] = field(default_factory=dict)


@dataclass
class Include:
    pattern: str
    line: int


def scan(text: str) -> Tuple[List[Section], List[Include]]:
    """Sections (with their options) and include directives of one file."""
    lines = text.split("\n")
    sections: List[Section] = []
    includes: List[Include] = []
    cur: Optional[Section] = None
    opt: Optional[OptionBlock] = None
    for i, raw in enumerate(lines):
        if _is_skipped(raw):
            continue
        line = _clean(raw)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if opt is not None and indent > opt.indent:
            opt.last = i
            if opt.value_indent is None:
                opt.value_indent = indent
            opt.values.append(line.strip())
            continue
        opt = None
        m = SECTION_RE.match(line)
        if m:
            name = m.group(1).strip()
            if cur is not None:
                cur.end = i
                cur = None
            if name.startswith("include "):
                includes.append(Include(name[8:].strip(), i))
                continue
            cur = Section(name, i, len(lines))
            sections.append(cur)
            continue
        if cur is None:
            continue
        parts = re.split(r"[:=]", line, maxsplit=1)
        name = parts[0].strip()
        value = parts[1] if len(parts) > 1 else ""
        values = [value.strip()] if value.strip() else []
        opt = OptionBlock(cur.name, name, i, i, indent, None, values)
        cur.options[name] = opt
    if cur is not None:
        # A section runs to its last non-blank line.
        end = len(lines)
        while end > cur.header + 1 and not lines[end - 1].strip():
            end -= 1
        cur.end = end
    return sections, includes


def get_list(text: str, option: str, section: str = AUTH) -> Optional[List[str]]:
    """The list an option holds in one file, or None when the file doesn't set it."""
    for sec in scan(text)[0]:
        if sec.name == section and option in sec.options:
            return [v for v in sec.options[option].values if v]
    return None


def add_to_list(text: str, option: str, add: List[str], base: Optional[List[str]] = None,
                section: str = AUTH) -> str:
    """Make ``option`` in ``section`` hold its values plus ``add``.

    When the file already sets the option, the missing values are added as
    new lines under it. When it doesn't, the option is written with
    ``base`` (what Moonraker uses now, from earlier files) plus ``add``,
    because an option set here replaces the earlier list as a whole. A
    missing section is added at the end of the file.
    """
    lines = text.split("\n")
    sections, _ = scan(text)
    target = None
    for sec in sections:
        if sec.name == section:
            target = sec  # the last one wins in Moonraker too
    if target is not None and option in target.options:
        block = target.options[option]
        have = [v for v in block.values if v]
        new = [v for v in add if v not in have]
        if not new:
            return text
        ind = " " * (block.value_indent if block.value_indent is not None else block.indent + 2)
        lines[block.last + 1: block.last + 1] = [ind + v for v in new]
        return "\n".join(lines)
    values = list(base or [])
    values += [v for v in add if v not in values]
    block = [f"{option}:"] + ["  " + v for v in values]
    if target is not None:
        lines[target.header + 1: target.header + 1] = block
        return "\n".join(lines)
    body = text.rstrip("\n")
    sep = "\n\n" if body else ""
    return body + sep + f"[{section}]\n" + "\n".join(block) + "\n"


# --- Following Moonraker's order across files ---------------------------------

Reader = Callable[[str], Optional[str]]  # path -> text (None: no such file)
Globber = Callable[[str], List[str]]  # absolute-ish pattern -> sorted paths


def resolve_include(including: str, pattern: str, glob: Globber) -> List[str]:
    if pattern.startswith("/"):
        full = posixpath.normpath(pattern)
    else:
        full = posixpath.normpath(posixpath.join(posixpath.dirname(including), pattern))
    return sorted(glob(full))


def effective(main: str, read: Reader, glob: Globber, option: str,
              section: str = AUTH) -> Tuple[Optional[List[str]], Optional[str], List[str]]:
    """What Moonraker ends up with for one option.

    Returns (values, the file that set them last, every file read in order).
    """
    order: List[str] = []
    result: List[Optional[object]] = [None, None]

    def walk(path: str, depth: int) -> None:
        if depth > 10 or path in order:
            return
        text = read(path)
        if text is None:
            return
        order.append(path)
        sections, includes = scan(text)
        events: List[Tuple[int, str, object]] = []
        for sec in sections:
            if sec.name == section and option in sec.options:
                events.append((sec.options[option].first, "opt", sec.options[option]))
        for inc in includes:
            events.append((inc.line, "inc", inc))
        for _, kind, obj in sorted(events, key=lambda e: e[0]):
            if kind == "opt":
                result[0] = [v for v in obj.values if v]  # type: ignore[attr-defined]
                result[1] = path
            else:
                for p in resolve_include(path, obj.pattern, glob):  # type: ignore[attr-defined]
                    walk(p, depth + 1)

    walk(main, 0)
    return result[0], result[1], order  # type: ignore[return-value]


def glob_from_list(paths: List[str]) -> Globber:
    """A globber over a known list of files (paths as the reader names them)."""

    def g(pattern: str) -> List[str]:
        return [p for p in paths if fnmatch.fnmatchcase(p, pattern)]

    return g


def include_patterns(main: str, read: Reader, glob: Globber) -> List[Tuple[str, str]]:
    """(including file, full pattern) for every include, in reading order."""
    out: List[Tuple[str, str]] = []
    seen: List[str] = []

    def walk(path: str, depth: int) -> None:
        if depth > 10 or path in seen:
            return
        text = read(path)
        if text is None:
            return
        seen.append(path)
        for inc in scan(text)[1]:
            if inc.pattern.startswith("/"):
                full = posixpath.normpath(inc.pattern)
            else:
                full = posixpath.normpath(posixpath.join(posixpath.dirname(path), inc.pattern))
            out.append((path, full))
            for p in resolve_include(path, inc.pattern, glob):
                walk(p, depth + 1)

    walk(main, 0)
    return out


OWN_FILE_STEM = "92_lanetag_link"


def candidate_files(main: str, order: List[str], includes: List[Tuple[str, str]]) -> List[str]:
    """Files Link may write its [authorization] changes to, best first.

    1. A user override file the firmware leaves alone (Zmod's
       mod_data/user.moonraker.conf).
    2. A new file of Link's own in a folder the config includes with a
       wildcard (the Snapmaker U1 extended firmware's
       extended/moonraker/*.cfg), so firmware updates keep it.
    The caller adds the file that sets the option last and moonraker.conf,
    and keeps the first candidate whose result checks out.
    """
    out: List[str] = []
    for p in order:
        if posixpath.basename(p) == "user.moonraker.conf":
            out.append(p)
    for _, pattern in includes:
        base = posixpath.basename(pattern)
        if base.count("*") == 1 and not any(c in base for c in "?[") and "*" not in posixpath.dirname(pattern):
            out.append(posixpath.join(posixpath.dirname(pattern), base.replace("*", OWN_FILE_STEM)))
    seen = set()
    return [p for p in out if not (p in seen or seen.add(p))]


@dataclass
class Plan:
    """What to write so Moonraker ends up with the wanted lists."""

    file: Optional[str]  # None: nothing to change
    old_text: str
    new_text: str
    is_new_file: bool
    before: Dict[str, List[str]]
    after: Dict[str, List[str]]


class PlanError(Exception):
    pass


def plan_auth(main: str, files: Dict[str, str], want: Dict[str, List[str]],
              extra_globbable: Optional[List[str]] = None,
              prefer: Optional[str] = None) -> Plan:
    """Plan the edit that makes every option in ``want`` include its values.

    ``files`` holds the text of moonraker.conf and every file it includes,
    keyed by path. Each candidate edit is checked by re-reading the whole
    config with it, so a file read too early to win is never used.
    """
    known = list(files)
    glob = glob_from_list(known + list(extra_globbable or []))

    def reader(fs: Dict[str, str]) -> Reader:
        return lambda p: fs.get(p)

    before: Dict[str, List[str]] = {}
    last_setter: Dict[str, Optional[str]] = {}
    order: List[str] = []
    for opt in want:
        vals, setter, order = effective(main, reader(files), glob, opt)
        before[opt] = vals or []
        last_setter[opt] = setter
    if all(all(v in before[o] for v in want[o]) for o in want):
        return Plan(None, "", "", False, before, before)

    incs = include_patterns(main, reader(files), glob)
    cands: List[str] = []
    if prefer:
        cands.append(prefer)
    cands += candidate_files(main, order, incs)
    for opt in want:
        if last_setter[opt]:
            cands.append(last_setter[opt])  # type: ignore[arg-type]
    cands.append(main)
    tried = set()
    for cand in cands:
        if cand in tried:
            continue
        tried.add(cand)
        old = files.get(cand)
        is_new = old is None
        text = old or ""
        if is_new:
            text = "# Added by LaneTag Link: lets Link and the listed web pages reach Moonraker.\n# Delete this file to undo.\n"
        for opt, add in want.items():
            text = add_to_list(text, opt, add, base=before[opt])
        trial = dict(files)
        trial[cand] = text
        tglob = glob_from_list(list(trial) + list(extra_globbable or []))
        after: Dict[str, List[str]] = {}
        ok = True
        for opt in want:
            vals, _, _ = effective(main, reader(trial), tglob, opt)
            after[opt] = vals or []
            if not all(v in after[opt] for v in want[opt]):
                ok = False
            if not all(v in after[opt] for v in before[opt]):
                ok = False  # never drop what was there
        if ok:
            return Plan(cand, old or "", text, is_new, before, after)
    raise PlanError("no file in this printer's Moonraker config could take the change")


@dataclass
class ListedFile:
    """A config file as Moonraker's /server/config lists it (in reading order)."""

    name: str  # as Moonraker names it
    sections: List[str]
    path: Optional[str]  # where Link can read and write it; None: Link can't
    text: Optional[str]


def plan_auth_listed(listed: List[ListedFile], before: Dict[str, List[str]], want: Dict[str, List[str]],
                     prefer: Optional[str] = None) -> Plan:
    """Plan the edit when some config files can't be read (outside Moonraker's
    config folder). ``before`` is what Moonraker reports it uses now.

    Without every file's text the include order can't be followed, so only
    a file read at or after the last one with an [authorization] section is
    used, and only when it sets the option to exactly what Moonraker uses
    (it is the one that set it) or doesn't set it at all.
    """
    if all(all(v in before.get(o, []) for v in want[o]) for o in want):
        return Plan(None, "", "", False, before, before)
    last_auth = max((i for i, f in enumerate(listed) if AUTH in f.sections), default=-1)
    if last_auth >= 0 and listed[last_auth].path is None:
        raise PlanError(f"{listed[last_auth].name} sets [authorization] and is outside Moonraker's config "
                        "folder: use SSH")
    cands = [f for i, f in enumerate(listed) if i >= max(last_auth, 0) and f.path is not None]
    cands.sort(key=lambda f: (f.path != prefer, posixpath.basename(f.path or "") != "user.moonraker.conf",
                              listed.index(f) != last_auth))
    for f in cands:
        text = f.text or ""
        owns = {opt: get_list(text, opt) for opt in want}
        if all(owns[o] is not None and all(v in owns[o] for v in want[o] + before.get(o, [])) for o in want):
            # Already written here; Moonraker hasn't been restarted since.
            return Plan(None, text, text, False, before, {o: owns[o] or [] for o in want})
        usable = True
        for opt in want:
            own = get_list(text, opt)
            if own is not None and own != before.get(opt, []):
                usable = False  # set here, but overridden later: editing it would change nothing
        if not usable:
            continue
        new = text
        for opt, add in want.items():
            new = add_to_list(new, opt, add, base=before.get(opt, []))
        after = {o: before.get(o, []) + [v for v in want[o] if v not in before.get(o, [])] for o in want}
        return Plan(f.path, text, new, False, before, after)
    raise PlanError("no file in Moonraker's config folder can take the change: use SSH")


def unified_diff(plan: Plan) -> str:
    import difflib

    if plan.file is None:
        return ""
    return "".join(difflib.unified_diff(
        plan.old_text.splitlines(True), plan.new_text.splitlines(True),
        fromfile=("/dev/null" if plan.is_new_file else plan.file), tofile=plan.file))
