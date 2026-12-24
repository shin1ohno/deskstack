"""Read the front matter and the headings of the skill, command and agent files. No YAML parser: standard library only."""


def front_matter(lines):
    """(the top-level keys of the leading '---' block, the index of its closing line), or None without such a block.

    The value of a key that goes on over indented lines is all of its lines."""
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        return None
    end = lines.index("---", 1)
    keys, last = {}, None
    for line in lines[1:end]:
        if line[:1].strip() and ":" in line:
            last, _, value = line.partition(":")
            last = last.strip()
            keys[last] = value.strip().strip("\"'")
        elif last is not None and line.strip():
            keys[last] = f"{keys[last]} {line.strip()}".strip()
    return keys, end


def headings(lines):
    """The heading lines outside fenced code blocks, in order."""
    found, fenced = [], False
    for line in lines:
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("#"):
            found.append(line.rstrip())
    return found
