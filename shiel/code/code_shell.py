"""A small, strict reader for the shell commands Auto mode may run without asking (code_policy).

It is not a shell. It understands words, quotes, backslashes, the operators ; && || | |& & and plain
redirects, and it gives up (parse() returns None) on everything else: newlines, grouping ( ) { },
command and process substitution, backticks, heredocs and here-strings, ${...}, $'...', zsh's =cmd and
anything unterminated. Giving up means "ask the user", so a construct this reader has never heard of
can't be approved by mistake. Shell keywords (if, for, ! ...) come out as ordinary first words, which
code_policy refuses.
"""
import dataclasses

KEYWORDS = frozenset(("!", "{", "}", "[[", "]]", "if", "then", "else", "elif", "fi", "for", "while", "until", "do",
                      "done", "case", "esac", "in", "select", "function", "time", "coproc", "repeat", "foreach", "end",
                      "always", "nocorrect", "noglob", "-"))


@dataclasses.dataclass
class Word:
    value: str                  # what the command receives (quotes and backslashes removed)
    brace: bool = False         # has an unquoted { (brace expansion)
    glob: bool = False          # has an unquoted * ? [


@dataclasses.dataclass
class Simple:
    words: list = dataclasses.field(default_factory=list)       # [Word]
    redirects: list = dataclasses.field(default_factory=list)   # [(operator, Word)]


class _Unclear(Exception):
    pass


def _tokens(text):
    """("word", Word) and ("op", "&&") tokens, raising _Unclear on anything not understood."""
    out, buf, word, i, n = [], [], None, 0, len(text)

    def cur():
        nonlocal word
        if word is None:
            word = Word("")
        return word

    def flush():
        nonlocal word, buf
        if word is not None:
            word.value = "".join(buf)
            out.append(("word", word))
        word, buf = None, []

    def dollar(j):
        if j + 1 < n and text[j + 1] in "=~^+":
            raise _Unclear                          # zsh's $=name, $~name ... still expand the variable
        if j + 1 < n and text[j + 1] in "({['\"":
            if not (text[j + 1] in "'\"" and j + 2 >= n):
                raise _Unclear
    while i < n:
        c = text[i]
        if c in " \t":
            flush()
            i += 1
        elif c == "\\":
            if i + 1 >= n:
                raise _Unclear
            cur()
            buf.append(text[i + 1])
            i += 2
        elif c == "'":
            end = text.find("'", i + 1)
            if end < 0:
                raise _Unclear
            cur()
            buf.append(text[i + 1:end])
            i = end + 1
        elif c == '"':
            cur()
            i += 1
            while True:
                if i >= n or text[i] == "`":
                    raise _Unclear
                d = text[i]
                if d == '"':
                    break
                if d == "\\" and i + 1 < n and text[i + 1] in '$`"\\':
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if d == "$" and i + 1 < n and text[i + 1] in "({[=~^+":
                    raise _Unclear
                buf.append(d)
                i += 1
            i += 1
        elif c in "`()":
            raise _Unclear
        elif c == "#" and word is None:
            break                                   # a comment: the rest of the line is not run
        elif c == "=" and word is None and i + 1 < n and text[i + 1] not in " \t=":
            raise _Unclear                          # zsh: =cmd expands to that program's path
        elif c in ";|&<>":
            # "2>x": the digits are the file descriptor, not an argument
            if c in "<>" and word is not None and "".join(buf).isdigit():
                word, buf = None, []
            flush()
            for op in ("&>>", "<<<", ">>!", ">>|", "&&", "||", "|&", ";;", "&>", "&!", "&|", "<<", "<>", "<&",
                       ">>", ">&", ">|", ">!", ";", "|", "&", "<", ">"):
                if text.startswith(op, i):
                    break
            i += len(op)
            if op in ("<<", "<<<", ";;", "&!", "&|") or (op[-1] in "<>" and text.startswith("(", i)):
                raise _Unclear
            out.append(("op", op))
        else:
            if c == "$":
                dollar(i)
            w = cur()
            if c == "{":
                w.brace = True
            if c in "*?[":
                w.glob = True
            buf.append(c)
            i += 1
    flush()
    return out


def parse(command):
    """[Simple] for every simple command in the line, or None when any part isn't understood."""
    if not isinstance(command, str):
        return None
    text = command.strip()
    if not text or "\n" in text or "\r" in text or "\0" in text:
        return None
    try:
        tokens = _tokens(text)
    except _Unclear:
        return None
    out, cur, redirect = [], Simple(), None
    for kind, tok in tokens:
        if kind == "word":
            if redirect:
                cur.redirects.append((redirect, tok))
                redirect = None
            else:
                cur.words.append(tok)
        elif redirect:
            return None
        elif "<" in tok or ">" in tok:
            redirect = tok
        else:                                       # ; && || | |& &
            if not cur.words and not cur.redirects:
                return None
            out.append(cur)
            cur = Simple()
            last = tok
    if redirect:
        return None
    if cur.words or cur.redirects:
        out.append(cur)
    elif not out or last not in (";", "&"):
        return None
    return out
