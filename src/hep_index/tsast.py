"""C, C++ and Fortran API extraction via tree-sitter (CONTRACT.md §tsast).

  available() -> bool                         tree-sitter + grammars importable
  language_of(rel) -> "C" | "C++" | "Fortran" | None
  extract_file(root, rel) -> TsFileInfo | None   (None = unreadable)
  link(infos, all_paths) -> (api, imports, calls)  cross-file pass, tuples for
                                                   the py_api/py_imports/py_calls tables

The counterpart of `pyast` for compiled codes: syntax only (nothing is built,
no compiler flags or headers needed; macros are not expanded), so the rows are
best effort, like pyast's. Rows go into the same tables as Python, with
`lang` set and qualified names joined by "::":

  C/C++    file (qualname = relative path), namespace, class, struct, union,
           enum, function, method, attribute (data member), variable,
           typedef (typedef / using), macro
  Fortran  file, module, program, subroutine, function, type (derived type),
           attribute (component), method (type-bound procedure), interface,
           variable (module variable / parameter)

A C/C++ function declared in one place (a class body, a header prototype) and
defined in another becomes ONE row at the declaration, with `defined_at` =
"path:first-last" of the body; calls inside the body are recorded under the
same qualname. `#include` and Fortran `use` are the imports. Calls are
resolved across files by `link`: C/C++ through enclosing namespaces, the
caller's class and its bases (`this->f()`, bare `f()`); Fortran (case
insensitive) through internal procedures, `use`d modules (transitively) and
external procedures. `obj.f()`, `p->f()`, `obj%f()` keep an empty target
(receiver type unknown), as Python's `x.meth()` does. Fortran `f(x)` inside an
expression is kept only if `f` resolves to a function (it may be an array).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from hep_index.pyast import PyApiRow, PyCall

_SUFFIX_LANG = {
    ".c": "C",
    ".h": "C++", ".hh": "C++", ".hpp": "C++", ".hxx": "C++", ".h++": "C++",
    ".cc": "C++", ".cpp": "C++", ".cxx": "C++", ".c++": "C++", ".C": "C++",
    ".icc": "C++", ".inl": "C++", ".tcc": "C++",
    ".f": "Fortran", ".F": "Fortran", ".for": "Fortran", ".f77": "Fortran",
    ".ftn": "Fortran", ".f90": "Fortran", ".F90": "Fortran", ".f95": "Fortran",
    ".F95": "Fortran", ".f03": "Fortran", ".F03": "Fortran", ".f08": "Fortran",
    ".F08": "Fortran",
}
_FIXED_FORM = {".f", ".F", ".for", ".f77", ".ftn"}
_MAX_DOC = 8000
_MAX_VALUE = 4000
_MAX_DEFAULT = 60
_MAX_SIG = 600

_parsers: dict[str, object] = {}


def available() -> bool:
    try:
        import tree_sitter  # noqa: F401
        import tree_sitter_c  # noqa: F401
        import tree_sitter_cpp  # noqa: F401
        import tree_sitter_fortran  # noqa: F401
    except ImportError:
        return False
    return True


def language_of(rel: str) -> str | None:
    return _SUFFIX_LANG.get(PurePosixPath(rel).suffix)


def _parser(lang: str):
    if lang not in _parsers:
        from tree_sitter import Language, Parser
        if lang == "C":
            import tree_sitter_c as g
        elif lang == "C++":
            import tree_sitter_cpp as g
        else:
            import tree_sitter_fortran as g
        _parsers[lang] = Parser(Language(g.language()))
    return _parsers[lang]


# ----------------------------------------------------------------- data types

@dataclass
class TsRow(PyApiRow):
    has_body: bool = False   # C/C++ function/method with a body here
    ptypes: str = ""         # C/C++ parameter types (+const), to pair decl/def


@dataclass
class TsCall(PyCall):
    name: str = ""           # last component of callee
    maybe: bool = False      # Fortran f(x) in an expression: call or array
    this: bool = False       # C++ this->f()

    def as_tuple(self) -> tuple:
        return (self.caller, self.callee, self.name, self.target, self.path,
                self.line)


@dataclass
class TsFileInfo:
    path: str
    lang: str
    rows: list[TsRow]
    imports: list[tuple[str, str, str, int]]   # (unit qualname, name, target, line)
    calls: list[TsCall] = field(default_factory=list)
    clean: bool = True       # parsed without ERROR nodes


# --------------------------------------------------------------- small helpers

def _text(node) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _flat(text: str) -> str:
    return " ".join(text.split())


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n - 3] + "..."


def _line(node) -> int:
    return node.start_point[0] + 1


def _end(node) -> int:
    return node.end_point[0] + 1


def _strip_tmpl(name: str) -> str:
    """'A<T, B<int>>' -> 'A'."""
    i = name.find("<")
    return name[:i] if i > 0 else name


def _clean_comment(text: str, fortran: bool) -> str:
    t = text.strip()
    if fortran:
        lines = [re.sub(r"^\s*!+[<>]?\s?", "", ln) for ln in t.splitlines()]
    elif t.startswith("/*"):
        t = t[2:]
        if t.endswith("*/"):
            t = t[:-2]
        t = t.lstrip("*!<")
        lines = [re.sub(r"^\s*\*+ ?", "", ln) for ln in t.splitlines()]
    else:
        lines = [re.sub(r"^\s*//[/!]?<?\s?", "", ln) for ln in t.splitlines()]
    return "\n".join(ln.rstrip() for ln in lines).strip()


def _doc_before(node, fortran: bool) -> str:
    """Comment block ending on the line just above `node` (or above its
    template<> / attribute wrapper)."""
    while node.parent is not None and node.parent.type == "template_declaration":
        node = node.parent
    parts: list[str] = []
    want = node.start_point[0] - 1
    sib = node.prev_sibling
    while sib is not None and sib.type == "comment" and sib.end_point[0] >= want:
        before = sib.prev_sibling
        if before is not None and before.end_point[0] == sib.start_point[0]:
            break  # trailing comment of the previous line's code, not a doc block
        parts.insert(0, _clean_comment(_text(sib), fortran))
        want = sib.start_point[0] - 1
        sib = before
    return _cut("\n".join(p for p in parts if p).strip(), _MAX_DOC)


def _doc_after_same_line(node, fortran: bool) -> str:
    sib = node.next_sibling
    if sib is not None and sib.type == "comment" \
            and sib.start_point[0] == node.end_point[0]:
        return _clean_comment(_text(sib), fortran)
    return ""


def _fixed_to_free(src: str) -> str:
    """Fixed-form Fortran -> free form, one output line per input line (so line
    numbers stay right): column-1 comments, column-6 continuations, columns >72
    dropped."""
    out: list[str] = []

    def code_end(s: str) -> int:  # index of a trailing ! comment, outside quotes
        q = None
        for i, ch in enumerate(s):
            if q:
                if ch == q:
                    q = None
            elif ch in "'\"":
                q = ch
            elif ch == "!":
                return i
        return len(s)

    for raw in src.split("\n"):
        line = raw.rstrip("\r")
        if line[:1] in ("c", "C", "*", "!", "d", "D"):
            out.append("!" + line[1:])
            continue
        if line.startswith("\t"):  # DEC tab format: tab, then digit = continuation
            body = line[1:]
            if body[:1].isdigit() and body[:1] != "0":
                line = "     &" + body[1:]
            else:
                line = "      " + body
        line = line[:72]
        if not line.strip():
            out.append(line)
            continue
        if len(line) > 5 and line[5] not in (" ", "0") and not line[:5].strip():
            for j in range(len(out) - 1, -1, -1):
                prev = out[j]
                if prev.strip() and not prev.lstrip().startswith("!"):
                    k = code_end(prev)
                    out[j] = prev[:k].rstrip() + " &" + (" " + prev[k:] if k < len(prev) else "")
                    break
            out.append("     &" + line[6:])
            continue
        out.append(line)
    return "\n".join(out)


_COND = re.compile(r"^\s*#\s*(if|ifdef|ifndef|elif|else|endif)\b(.*)")


def _first_branch(src: str, comment: str) -> str:
    """Keep one consistent version of #if/#ifdef blocks: the first branch, or
    the #else of an `#if 0`; directives and the other branches become comments
    (same number of lines). Conditionals that split a unit (a Fortran
    subroutine header in each branch, a C brace opened in both) otherwise make
    the parse fail. #define/#include lines are kept."""
    out: list[str] = []
    stack: list[list[bool]] = []  # [parent active, a branch already taken]
    active = True
    for line in src.split("\n"):
        m = _COND.match(line)
        if m:
            d, rest = m.group(1), m.group(2)
            if d in ("if", "ifdef", "ifndef"):
                zero = d == "if" and re.split(r"//|/\*", rest)[0].strip() == "0"
                stack.append([active, not zero])
                active = active and not zero
            elif d in ("elif", "else") and stack:
                parent, taken = stack[-1]
                active = parent and not taken
                stack[-1][1] = True
            elif d == "endif" and stack:
                active = stack.pop()[0]
            out.append(comment + line)
        elif active or not line.strip():
            out.append(line)
        else:
            out.append(comment + line)
    return "\n".join(out)


def _has_error(node) -> bool:
    return node.has_error


# ------------------------------------------------------------------- C / C++

_SPECIFIERS = {"static", "inline", "virtual", "explicit", "constexpr", "consteval",
               "extern", "friend", "mutable", "thread_local"}
_TYPE_NODES = {"class_specifier": "class", "struct_specifier": "struct",
               "union_specifier": "union", "enum_specifier": "enum"}
_DECLARATOR_WRAPPERS = {"pointer_declarator", "reference_declarator",
                        "parenthesized_declarator", "attributed_declarator",
                        "array_declarator", "init_declarator"}


def _name_parts(node) -> list[str]:
    """Qualified-name components of a declarator name ('N::A::f' -> [N, A, f])."""
    if node is None:
        return []
    if node.type == "qualified_identifier":
        scope = node.child_by_field_name("scope")
        parts = [_strip_tmpl(p) for p in _text(scope).split("::") if p] \
            if scope is not None else []
        return parts + _name_parts(node.child_by_field_name("name"))
    if node.type in ("template_function", "template_type", "template_method"):
        return [_text(node.child_by_field_name("name"))]
    return [_flat(_text(node))]


def _func_declarator(decl):
    """function_declarator under pointer/reference wrappers; (node, n_ptr, refs)."""
    d, marks = decl, ""
    while d is not None and d.type != "function_declarator":
        if d.type == "pointer_declarator":
            marks += "*"
        elif d.type == "reference_declarator":
            marks += "&" if "&&" not in _text(d)[:2] else "&&"
        if d.type in _DECLARATOR_WRAPPERS:
            nxt = d.child_by_field_name("declarator")
            if nxt is None:
                named = [c for c in d.named_children if c.type != "attribute_declaration"]
                nxt = named[-1] if named else None
            d = nxt
        else:
            return None, ""
    return d, marks


def _var_name_and_marks(decl) -> tuple[str | None, str, object]:
    """(name, pointer/array marks, init value node) of a variable declarator."""
    marks, value, d = "", None, decl
    while d is not None:
        t = d.type
        if t in ("identifier", "field_identifier"):
            return _text(d), marks, value
        if t == "init_declarator":
            value = d.child_by_field_name("value")
            d = d.child_by_field_name("declarator")
        elif t == "pointer_declarator":
            marks += "*"
            d = d.child_by_field_name("declarator")
        elif t == "reference_declarator":
            marks += "&"
            d = d.named_children[-1] if d.named_children else None
        elif t == "array_declarator":
            size = d.child_by_field_name("size")
            marks += "[" + _flat(_text(size)) + "]" if size is not None else "[]"
            d = d.child_by_field_name("declarator")
        elif t in ("parenthesized_declarator", "attributed_declarator",
                   "bitfield_clause"):
            d = d.named_children[0] if d.named_children else None
        else:
            return None, marks, value
    return None, marks, value


def _specifiers(node) -> list[str]:
    out = []
    for c in node.children:
        if c.type in _SPECIFIERS:
            out.append(c.type)
        elif c.type in ("storage_class_specifier", "explicit_function_specifier",
                        "virtual_function_specifier"):
            word = _text(c).split("(")[0].strip()
            if word in _SPECIFIERS:
                out.append(word)
        elif c.type == "type_qualifier" and _text(c) in ("constexpr", "consteval"):
            out.append(_text(c))
    return out


def _param_types(plist, fd) -> str:
    """Parameter types without names/defaults (+ trailing const), for pairing a
    declaration with its out-of-line definition."""
    out = []
    for p in plist.named_children if plist is not None else []:
        if p.type == "comment":
            continue
        t = _text(p)
        dflt = p.child_by_field_name("default_value")
        if dflt is not None:
            t = t[:dflt.start_byte - p.start_byte].rstrip().rstrip("=")
        decl = p.child_by_field_name("declarator")
        name, _, _ = _var_name_and_marks(decl) if decl is not None else (None, "", None)
        if name:
            t = re.sub(r"\b" + re.escape(name) + r"\b(?!.*\b" + re.escape(name)
                       + r"\b)", "", t)
        out.append(_flat(t).replace(" *", "*").replace(" &", "&"))
    quals = [_text(c) for c in fd.children if c.type == "type_qualifier"]
    return "(" + ",".join(out) + ")" + ("const" if "const" in quals else "")


class _CExtractor:
    def __init__(self, rel: str, lang: str, src: bytes):
        self.rel, self.lang, self.src = rel, lang, src
        self.rows: list[TsRow] = []
        self.imports: list[tuple[str, str, str, int]] = []
        self.calls: list[TsCall] = []

    # scope: list of qualname parts; parent: qualname of the enclosing row
    def row(self, parts, kind, node, parent, signature="", doc="", **kw) -> TsRow:
        r = TsRow(qualname="::".join(parts), name=parts[-1], kind=kind,
                  path=self.rel, line=_line(node), end_line=_end(node),
                  parent=parent, signature=_cut(signature, _MAX_SIG), doc=doc,
                  lang=self.lang, **kw)
        self.rows.append(r)
        return r

    def run(self, root) -> None:
        self.body(root, [], self.rel, access=None)

    def body(self, node, scope, parent, access):
        """Declarations in a translation unit / namespace / class body."""
        for c in node.named_children:
            t = c.type
            if t == "access_specifier":
                access = _text(c).strip().rstrip(":").strip()
                continue
            self.decl(c, scope, parent, access, template="")

    def decl(self, c, scope, parent, access, template):
        t = c.type
        fortran = False
        if t in ("preproc_if", "preproc_ifdef", "preproc_else", "preproc_elif",
                 "preproc_elifdef", "linkage_specification", "declaration_list",
                 "ERROR"):  # ERROR: recover the declarations inside a bad region
            inner = c.child_by_field_name("body") if t == "linkage_specification" else c
            if inner is not None:
                self.body(inner, scope, parent, access)
            return
        if t == "template_declaration":
            params = c.child_by_field_name("parameters")
            tmpl = "template " + _flat(_text(params)) if params is not None else "template"
            for inner in c.named_children:
                if inner.type not in ("template_parameter_list", "comment"):
                    self.decl(inner, scope, parent, access, tmpl)
            return
        if t == "namespace_definition":
            name = c.child_by_field_name("name")
            body = c.child_by_field_name("body")
            if name is None:  # anonymous namespace: file-local, no scope of its own
                if body is not None:
                    self.body(body, scope, parent, access=None)
                return
            parts = scope + [p for p in _text(name).split("::") if p]
            r = self.row(parts, "namespace", c, parent,
                         doc=_doc_before(c, fortran))
            if body is not None:
                self.body(body, parts, r.qualname, access=None)
            return
        if t in _TYPE_NODES:
            self.type_spec(c, scope, parent, access, template, doc_node=c)
            return
        if t == "function_definition":
            self.function(c, scope, parent, access, template, has_body=True)
            return
        if t in ("declaration", "field_declaration"):
            self.declaration(c, scope, parent, access, template)
            return
        if t in ("type_definition", "alias_declaration"):
            self.typedef(c, scope, parent, access, template)
            return
        if t in ("preproc_def", "preproc_function_def"):
            name = c.child_by_field_name("name")
            if name is None:
                return
            val = _flat(_text(c.child_by_field_name("value")))
            params = c.child_by_field_name("parameters")
            sig = _flat(_text(params)) if params is not None else (
                "= " + _cut(val, _MAX_DEFAULT) if val else "")
            self.row([_text(name)], "macro", c, parent, signature=sig,
                     doc=_doc_before(c, fortran), value=_cut(val, _MAX_VALUE))
            return
        if t == "preproc_include":
            path = c.child_by_field_name("path")
            if path is not None:
                inc = _text(path).strip()
                self.imports.append((self.rel, inc.strip('<>"'), inc, _line(c)))
            return

    def type_spec(self, c, scope, parent, access, template, doc_node, alias=None):
        kind = _TYPE_NODES[c.type]
        body = c.child_by_field_name("body")
        name = c.child_by_field_name("name")
        if body is None:
            return None  # forward declaration / elaborated type use
        if name is not None:
            nparts = _name_parts(name)
        elif alias:
            nparts = [alias]
        else:
            return None  # anonymous struct/enum member: its fields belong to the parent
        parts = scope + nparts if len(nparts) == 1 else nparts
        bases = []
        for bc in c.named_children:
            if bc.type == "base_class_clause":
                for b in bc.named_children:
                    if b.type not in ("access_specifier", "virtual", "comment"):
                        bases.append(_flat(_text(b)))
        decos = []
        if access in ("private", "protected"):
            decos.append(access)
        if kind == "enum":
            r = self.row(parts, kind, c, parent, signature=template,
                         doc=_doc_before(doc_node, False), bases=bases,
                         decorators=decos, value=_cut(_flat(_text(body)), _MAX_VALUE))
            return r
        r = self.row(parts, kind, c, parent, signature=template,
                     doc=_doc_before(doc_node, False), bases=bases, decorators=decos)
        self.body(body, parts, r.qualname,
                  access="private" if kind == "class" else "public")
        ctor = next((m for m in self.rows if m.parent == r.qualname
                     and m.name == parts[-1] and m.kind == "method"
                     and "private" not in m.decorators), None)
        if ctor is not None:
            sig = ctor.signature.split(" -> ")[0]
            r.signature = (template + " " if template else "") + sig
        return r

    def function(self, c, scope, parent, access, template, has_body,
                 declarator=None, specs_node=None):
        fd, marks = _func_declarator(declarator if declarator is not None
                                     else c.child_by_field_name("declarator"))
        if fd is None:
            return
        nparts = _name_parts(fd.child_by_field_name("declarator"))
        if not nparts or not nparts[-1]:
            return
        in_class = parent != self.rel and any(
            r.qualname == parent and r.kind in ("class", "struct", "union")
            for r in self.rows[-200:])
        parts = scope + nparts
        if len(nparts) > 1:  # out-of-line definition: A::f inside namespace scope
            parent_q = "::".join(parts[:-1])
        else:
            parent_q = parent
        plist = fd.child_by_field_name("parameters")
        rtype = c.child_by_field_name("type")
        sig = _flat(_text(plist)) if plist is not None else "()"
        trailing = []
        for q in fd.children:
            if q.type in ("type_qualifier", "virtual_specifier", "noexcept",
                          "throw_specifier"):
                trailing.append(_flat(_text(q)))
            elif q.type == "trailing_return_type":
                rtype = q
        if trailing:
            sig += " " + " ".join(trailing)
        decos = _specifiers(specs_node if specs_node is not None else c)
        tail = _text(c)[-40:]
        if re.search(r"=\s*0\s*;\s*$", tail):
            decos.append("pure")
        elif re.search(r"=\s*default\s*;\s*$", tail):
            decos.append("default")
        elif re.search(r"=\s*delete\s*;\s*$", tail):
            decos.append("delete")
        decos += [v for v in trailing if v in ("override", "final")]
        if access in ("private", "protected"):
            decos.append(access)
        if rtype is not None:
            rt = _flat(_text(rtype)).removeprefix("->").strip()
            sig += " -> " + rt + marks
        if template:
            sig = template + " " + sig
        doc = _doc_before(c, False) or _doc_after_same_line(c, False)
        r = self.row(parts, "method" if in_class else "function", c, parent_q,
                     signature=sig, doc=doc, decorators=decos, has_body=has_body,
                     ptypes=_param_types(plist, fd))
        if has_body:
            body = c.child_by_field_name("body")
            if body is not None:
                self.collect_calls(body, r.qualname)

    def declaration(self, c, scope, parent, access, template):
        typ = c.child_by_field_name("type")
        if typ is not None and typ.type in _TYPE_NODES:
            self.type_spec(typ, scope, parent, access, template, doc_node=c)
        declarators = c.children_by_field_name("declarator")
        if not declarators and typ is None and c.type == "declaration":
            return
        for d in declarators:
            fd, _ = _func_declarator(d)
            if fd is not None:
                self.function(c, scope, parent, access, template, has_body=False,
                              declarator=d)
                continue
            name, marks, value = _var_name_and_marks(d)
            if not name:
                continue
            in_class = c.type == "field_declaration"
            if not in_class and scope and parent != self.rel:
                in_class = any(r.qualname == parent and r.kind in
                               ("class", "struct", "union") for r in self.rows[-200:])
            sig = ": " + (_flat(_text(typ)) if typ is not None else "") + marks
            dflt = value if value is not None else c.child_by_field_name("default_value")
            if dflt is not None:
                sig += " = " + _cut(_flat(_text(dflt)), _MAX_DEFAULT)
            decos = _specifiers(c)
            if access in ("private", "protected"):
                decos.append(access)
            doc = _doc_before(c, False) or _doc_after_same_line(c, False)
            self.row(scope + [name], "attribute" if in_class else "variable", c,
                     parent, signature=sig, doc=doc, decorators=decos,
                     value=_cut(_flat(_text(value)), _MAX_VALUE)
                     if value is not None and len(_text(value)) > _MAX_DEFAULT else "")

    def typedef(self, c, scope, parent, access, template):
        typ = c.child_by_field_name("type")
        if c.type == "alias_declaration":
            name = c.child_by_field_name("name")
            if name is not None:
                self.row(scope + [_text(name)], "typedef", c, parent,
                         signature=(template + " " if template else "") + "= "
                         + _cut(_flat(_text(typ)), _MAX_SIG),
                         doc=_doc_before(c, False))
            return
        names = []
        for d in c.children_by_field_name("declarator"):
            n, marks, _ = _var_name_and_marks(d)
            if n is None and d.type == "type_identifier":
                n, marks = _text(d), ""
            if n is None:
                fd, _ = _func_declarator(d)  # typedef of a function pointer
                if fd is not None:
                    inner = fd.child_by_field_name("declarator")
                    while inner is not None and inner.type not in (
                            "type_identifier", "identifier"):
                        inner = inner.named_children[-1] if inner.named_children else None
                    n = _text(inner) if inner is not None else None
            if n:
                names.append((n, marks))
        if typ is not None and typ.type in _TYPE_NODES \
                and typ.child_by_field_name("body") is not None \
                and typ.child_by_field_name("name") is None and names:
            # typedef struct { ... } Name;  -> the struct is Name
            self.type_spec(typ, scope, parent, access, template, doc_node=c,
                           alias=names[0][0])
            names = names[1:]
        elif typ is not None and typ.type in _TYPE_NODES:
            self.type_spec(typ, scope, parent, access, template, doc_node=c)
        for n, marks in names:
            self.row(scope + [n], "typedef", c, parent,
                     signature="= " + _cut(_flat(_text(typ)) + marks, _MAX_SIG),
                     doc=_doc_before(c, False))

    def collect_calls(self, body, caller):
        stack = [body]
        while stack:
            n = stack.pop()
            t = n.type
            if t == "call_expression":
                fn = n.child_by_field_name("function")
                self.call(fn, caller, n)
            elif t == "new_expression":
                typ = n.child_by_field_name("type")
                if typ is not None:
                    nm = _strip_tmpl(_flat(_text(typ)))
                    self.calls.append(TsCall(caller=caller, callee=nm, target="",
                                             path=self.rel, line=_line(n),
                                             name=nm.split("::")[-1]))
            stack.extend(reversed(n.named_children))

    def call(self, fn, caller, n):
        if fn is None:
            return
        t = fn.type
        this = False
        if t == "identifier":
            callee = name = _text(fn)
        elif t in ("qualified_identifier", "template_function"):
            parts = _name_parts(fn)
            callee, name = "::".join(parts), parts[-1]
        elif t == "field_expression":
            arg = fn.child_by_field_name("argument")
            fld = fn.child_by_field_name("field")
            op = "->" if "->" in _text(fn)[len(_text(arg)):len(_text(arg)) + 3] else "."
            name = _name_parts(fld)[-1] if fld is not None else ""
            this = arg is not None and arg.type == "this"
            callee = _flat(_text(arg)) + op + name
        else:
            return
        if not name:
            return
        self.calls.append(TsCall(caller=caller, callee=_cut(callee, 200), target="",
                                 path=self.rel, line=_line(n), name=name, this=this))


# -------------------------------------------------------------------- Fortran

_F_UNITS = {"module": "module", "program": "program", "subroutine": "subroutine",
            "function": "function", "submodule": "module",
            "module_procedure": "subroutine"}


def _f_stmt(node):
    for c in node.named_children:
        if c.type.endswith("_statement"):
            return c
    return None


def _f_name(stmt) -> str | None:
    if stmt is None:
        return None
    n = stmt.child_by_field_name("name")
    if n is None:
        for c in stmt.named_children:
            if c.type in ("name", "type_name", "identifier"):
                n = c
                break
    return _text(n).strip() if n is not None else None


def _f_decl_names(decl) -> list[str]:
    out = []
    for c in decl.named_children:
        n = c
        while n is not None and n.type not in ("identifier",):
            if n.type in ("init_declarator", "sized_declarator", "pointer_init_declarator",
                          "data_declarator", "coarray_declarator"):
                n = n.named_children[0] if n.named_children else None
            else:
                n = None
        if n is not None and n is not decl.named_children[0]:
            out.append(_text(n))
    return out


def _f_decl_type(decl) -> tuple[str, list[str]]:
    typ, quals = "", []
    for c in decl.named_children:
        if c.type in ("intrinsic_type", "derived_type", "procedure_declaration"):
            typ = _flat(_text(c))
        elif c.type == "type_qualifier":
            quals.append(_flat(_text(c)))
    return typ, quals


class _FExtractor:
    def __init__(self, rel: str, src: bytes):
        self.rel = rel
        self.rows: list[TsRow] = []
        self.imports: list[tuple[str, str, str, int]] = []
        self.calls: list[TsCall] = []

    def row(self, parts, kind, node, parent, signature="", doc="", **kw) -> TsRow:
        r = TsRow(qualname="::".join(parts), name=parts[-1], kind=kind,
                  path=self.rel, line=_line(node), end_line=_end(node),
                  parent=parent, signature=_cut(signature, _MAX_SIG), doc=doc,
                  lang="Fortran", **kw)
        self.rows.append(r)
        return r

    def run(self, root):
        self.units(root, [], self.rel)

    def units(self, node, scope, parent):
        for c in node.named_children:
            t = c.type
            if t in _F_UNITS:
                self.unit(c, scope, parent)
            elif t in ("internal_procedures", "module_procedures"):
                self.units(c, scope, parent)
            elif t.startswith("preproc_") or t == "ERROR":
                self.units(c, scope, parent)

    def unit(self, c, scope, parent):
        t = c.type
        stmt = _f_stmt(c)
        name = _f_name(stmt)
        if not name:
            return
        kind = _F_UNITS[t]
        parts = scope + [name]
        doc = _doc_before(c, True) or self.doc_after_stmt(c)
        decos = []
        if stmt is not None:
            for q in stmt.named_children:
                if q.type == "procedure_qualifier":
                    decos.append(_flat(_text(q)).lower())
        r = self.row(parts, kind, c, parent, doc=doc, decorators=decos)
        decls = {}   # local name (lower) -> (type, quals)
        for d in c.named_children:
            if d.type == "use_statement":
                mod = next((x for x in d.named_children if x.type == "module_name"), None)
                if mod is not None:
                    m = _text(mod).strip()
                    self.imports.append((r.qualname, m, m, _line(d)))
            elif d.type == "variable_declaration":
                typ, quals = _f_decl_type(d)
                for n in _f_decl_names(d):
                    decls[n.lower()] = (typ, quals, d)
            elif d.type == "derived_type_definition" and kind in ("module", "program"):
                self.derived_type(d, parts, r.qualname)
            elif d.type == "interface" and kind in ("module", "program"):
                self.interface(d, parts, r.qualname)
        if kind in ("subroutine", "function"):
            r.signature = self.proc_signature(stmt, decls, kind)
        elif kind == "module":
            for n, (typ, quals, d) in decls.items():
                if any(q.lower().startswith("private") for q in quals):
                    continue
                orig = next((x for x in _f_decl_names(d) if x.lower() == n), n)
                val = ""
                for dd in d.named_children:
                    if dd.type == "init_declarator" and _text(dd.named_children[0]).lower() == n:
                        v = dd.child_by_field_name("right") or (
                            dd.named_children[-1] if len(dd.named_children) > 1 else None)
                        val = _flat(_text(v)) if v is not None else ""
                sig = ": " + ", ".join([typ] + quals) + (
                    " = " + _cut(val, _MAX_DEFAULT) if val else "")
                self.row(parts + [orig], "variable", d, r.qualname, signature=sig,
                         doc=_doc_after_same_line(d, True),
                         value=_cut(val, _MAX_VALUE) if len(val) > _MAX_DEFAULT else "")
        if kind != "module":
            self.collect_calls(c, r.qualname)
        for d in c.named_children:
            if d.type in ("internal_procedures", "module_procedures"):
                self.units(d, parts, r.qualname)
        return r

    def doc_after_stmt(self, c) -> str:
        """Comment block right after the unit's first statement (SPheno style)."""
        parts, started = [], False
        for d in c.children:
            if not started:
                started = d.type.endswith("_statement")
                continue
            if d.type == "comment":
                parts.append(_clean_comment(_text(d), True))
            elif d.is_named:
                break
        return _cut("\n".join(p for p in parts if p).strip(), _MAX_DOC)

    def proc_signature(self, stmt, decls, kind) -> str:
        args = []
        params = stmt.child_by_field_name("parameters") if stmt is not None else None
        if params is None and stmt is not None:
            params = next((x for x in stmt.named_children if x.type == "parameters"), None)
        for a in params.named_children if params is not None else []:
            n = _text(a)
            typ, quals, _ = decls.get(n.lower(), ("", [], None))
            desc = ", ".join([x for x in [typ] + quals if x])
            args.append(f"{n}: {desc}" if desc else n)
        sig = "(" + ", ".join(args) + ")"
        if kind == "function" and stmt is not None:
            rtype = next((_flat(_text(x)) for x in stmt.named_children
                          if x.type in ("intrinsic_type", "derived_type")), "")
            res = next((x for x in stmt.named_children if x.type == "function_result"), None)
            rname = _text(res.named_children[0]) if res is not None and res.named_children \
                else _f_name(stmt)
            if not rtype and rname:
                rtype = decls.get(rname.lower(), ("", [], None))[0]
            if rtype:
                sig += " -> " + rtype
        return sig

    def derived_type(self, d, scope, parent):
        stmt = next((x for x in d.named_children if x.type == "derived_type_statement"), None)
        if stmt is None:
            return
        name = next((_text(x) for x in stmt.named_children if x.type == "type_name"), None)
        if not name:
            return
        bases = [_text(b.named_children[0]) for b in stmt.named_children
                 if b.type == "base_type_specifier" and b.named_children]
        parts = scope + [name]
        r = self.row(parts, "type", d, parent, doc=_doc_before(d, True), bases=bases)
        for x in d.named_children:
            if x.type == "variable_declaration":
                typ, quals = _f_decl_type(x)
                for n in _f_decl_names(x):
                    self.row(parts + [n], "attribute", x, r.qualname,
                             signature=": " + ", ".join([typ] + quals),
                             doc=_doc_after_same_line(x, True))
            elif x.type == "derived_type_procedures":
                for ps in x.named_children:
                    if ps.type != "procedure_statement":
                        continue
                    for b in ps.named_children:
                        if b.type != "binding":
                            continue
                        bn = next((y for y in b.named_children if y.type == "binding_name"), None)
                        mn = next((y for y in b.named_children if y.type == "method_name"), None)
                        bname = _flat(_text(bn)) if bn is not None and _text(bn).strip() \
                            else _flat(_text(mn))
                        if not bname:
                            continue
                        impl = _flat(_text(mn)) if mn is not None else bname
                        self.row(parts + [bname], "method", ps, r.qualname,
                                 signature="=> " + impl)

    def interface(self, d, scope, parent):
        stmt = next((x for x in d.named_children if x.type == "interface_statement"), None)
        name = None
        if stmt is not None:
            n = next((x for x in stmt.named_children if x.type == "name"), None)
            name = _text(n).strip() if n is not None else None
        procs = []
        for x in d.named_children:
            if x.type == "procedure_statement":
                procs += [_text(y) for y in x.named_children if y.type in ("method_name", "identifier", "name")]
            elif x.type in ("function", "subroutine"):
                nm = _f_name(_f_stmt(x))
                if nm:
                    procs.append(nm)
        if not name:
            return  # unnamed interface block: explicit interfaces of externals
        self.row(scope + [name], "interface", d, parent,
                 signature="=> " + ", ".join(procs), doc=_doc_before(d, True),
                 value=", ".join(procs))

    def collect_calls(self, unit, caller):
        stack = [x for x in unit.named_children
                 if x.type not in ("internal_procedures", "module_procedures",
                                   "derived_type_definition", "interface")]
        while stack:
            n = stack.pop()
            t = n.type
            if t == "subroutine_call":
                tgt = n.named_children[0] if n.named_children else None
                self.call(tgt, caller, n, maybe=False)
            elif t == "call_expression":
                tgt = n.named_children[0] if n.named_children else None
                if tgt is not None and tgt.type == "identifier":
                    self.call(tgt, caller, n, maybe=True)
            if t not in ("internal_procedures", "module_procedures"):
                stack.extend(reversed(n.named_children))

    def call(self, tgt, caller, n, maybe):
        if tgt is None:
            return
        if tgt.type == "identifier":
            callee = name = _text(tgt)
        elif tgt.type == "derived_type_member_expression":
            callee = _flat(_text(tgt))
            name = callee.rsplit("%", 1)[-1].strip()
        else:
            return
        self.calls.append(TsCall(caller=caller, callee=_cut(callee, 200), target="",
                                 path=self.rel, line=_line(n), name=name, maybe=maybe))


# ------------------------------------------------------------------ per file

def extract_file(root: Path, rel: str) -> TsFileInfo | None:
    lang = language_of(rel)
    if lang is None:
        return None
    try:
        src = (root / rel).read_bytes()
    except OSError:
        return None
    if re.search(rb"(?m)^\s*#\s*(if|ifdef|ifndef)\b", src):
        src = _first_branch(src.decode("utf-8", "replace"),
                            "!" if lang == "Fortran" else "//").encode("utf-8")
    if lang == "Fortran" and PurePosixPath(rel).suffix in _FIXED_FORM:
        src = _fixed_to_free(src.decode("utf-8", "replace")).encode("utf-8")
    tree = _parser(lang).parse(src)
    root_node = tree.root_node
    n_lines = len(src.splitlines()) or 1
    if lang == "Fortran":
        ex = _FExtractor(rel, src)
    else:
        ex = _CExtractor(rel, lang, src)
    ex.run(root_node)
    first = next((c for c in root_node.children if c.type == "comment"), None)
    fdoc = ""
    if first is not None and first.start_point[0] <= 2:
        fdoc = _clean_comment(_text(first), lang == "Fortran")
    file_row = TsRow(qualname=rel, name=PurePosixPath(rel).name, kind="file",
                     path=rel, line=1, end_line=n_lines, parent="", signature="",
                     doc=_cut(fdoc, _MAX_DOC), lang=lang)
    return TsFileInfo(path=rel, lang=lang, rows=[file_row] + ex.rows,
                      imports=ex.imports, calls=ex.calls,
                      clean=not _has_error(root_node))


# ------------------------------------------------------------ cross-file link

_CALLABLE = {"function", "method", "subroutine", "class", "struct", "macro",
             "interface", "type"}


def link(infos: list[TsFileInfo], all_paths: list[str]):
    """Pair C/C++ declarations with definitions, fix out-of-line kinds, resolve
    includes and calls. Returns (api tuples, import tuples, call tuples)."""
    rows = [r for i in infos for r in i.rows]
    by_q: dict[str, list[TsRow]] = {}
    for r in rows:
        by_q.setdefault(r.qualname, []).append(r)
    kinds = {r.qualname: r.kind for r in rows}

    # out-of-line definitions: A::f is a method when A is a class
    for r in rows:
        if r.lang != "Fortran" and r.kind == "function" and r.parent \
                and kinds.get(r.parent) in ("class", "struct", "union"):
            r.kind = "method"

    # pair declarations with definitions (C/C++)
    drop: set[int] = set()
    for q, group in by_q.items():
        decls = [r for r in group if r.kind in ("function", "method") and not r.has_body
                 and r.lang != "Fortran"]
        defs = [r for r in group if r.kind in ("function", "method") and r.has_body]
        if not decls or not defs:
            continue
        free = list(decls)
        for d in defs:
            match = next((x for x in free if x.ptypes == d.ptypes), None)
            if match is None and len(free) == 1 and len(defs) == 1:
                match = free[0]
            if match is None:
                continue
            free.remove(match)
            match.defined_at = f"{d.path}:{d.line}-{d.end_line}"
            if not match.doc:
                match.doc = d.doc
            if match.kind == "function" and d.kind == "method":
                match.kind = "method"
            drop.add(id(d))
    for r in rows:
        if r.kind in ("function", "method") and not r.has_body and not r.defined_at \
                and r.lang != "Fortran" and "pure" not in r.decorators \
                and "default" not in r.decorators and "delete" not in r.decorators:
            r.decorators.append("declaration_only")
    rows = [r for r in rows if id(r) not in drop]
    quals = {r.qualname for r in rows}
    kinds = {r.qualname: r.kind for r in rows}

    # includes -> relative paths when the header is in the codebase
    suffix_map: dict[str, list[str]] = {}
    for p in all_paths:
        parts = p.split("/")
        for i in range(len(parts)):
            suffix_map.setdefault("/".join(parts[i:]), []).append(p)
    imports = []
    for info in infos:
        for unit, name, written, line in info.imports:
            target = name
            if info.lang != "Fortran":
                cands = suffix_map.get(name, [])
                if cands:
                    here = str(PurePosixPath(info.path).parent)
                    local = [c for c in cands if str(PurePosixPath(c).parent) == here]
                    target = (local or sorted(cands, key=len))[0]
                else:
                    target = written
            imports.append((unit, name, target, line))

    # C/C++ class bases -> qualnames (for this->f() through bases)
    bases: dict[str, list[str]] = {}
    for r in rows:
        if r.kind in ("class", "struct") and r.bases:
            ns = r.qualname.split("::")[:-1]
            out = []
            for b in r.bases:
                b = _strip_tmpl(b.replace("virtual ", "").strip())
                hit = _c_lookup(b, ns, quals)
                out.append(hit or b)
            bases[r.qualname] = out
        elif r.kind == "type" and r.bases:  # Fortran extends(): same module first
            mod = r.qualname.rsplit("::", 1)[0]
            bases[r.qualname] = [f"{mod}::{b}" if f"{mod}::{b}" in quals else b
                                 for b in r.bases]

    def method(cls: str, m: str, depth: int = 0) -> str | None:
        if f"{cls}::{m}" in quals:
            return f"{cls}::{m}"
        if depth > 8:
            return None
        for b in bases.get(cls, []):
            hit = method(b, m, depth + 1)
            if hit:
                return hit
        return None

    # Fortran name tables (case-insensitive)
    f_lower: dict[str, str] = {}
    for r in rows:
        if r.lang == "Fortran":
            f_lower.setdefault(r.qualname.lower(), r.qualname)
    f_uses: dict[str, list[str]] = {}
    for unit, name, target, _ in imports:
        if "::" in unit or unit in kinds:
            mod = f_lower.get(target.lower())
            if mod:
                f_uses.setdefault(unit, []).append(mod)

    def f_visible_modules(unit: str) -> list[str]:
        """Modules used by unit and its hosts, transitively."""
        out, todo = [], []
        parts = unit.split("::")
        for i in range(len(parts), 0, -1):
            todo += f_uses.get("::".join(parts[:i]), [])
        seen: set[str] = set()
        while todo:
            m = todo.pop(0)
            if m in seen:
                continue
            seen.add(m)
            out.append(m)
            todo += f_uses.get(m, [])
        return out

    def f_resolve(caller: str, name: str) -> str | None:
        n = name.lower()
        parts = caller.split("::")
        for i in range(len(parts), 0, -1):  # internal procedures, then hosts
            hit = f_lower.get("::".join(parts[:i]).lower() + "::" + n)
            if hit and kinds.get(hit) in _CALLABLE:
                return hit
        for m in f_visible_modules(caller):
            hit = f_lower.get(m.lower() + "::" + n)
            if hit and kinds.get(hit) in _CALLABLE:
                return hit
        hit = f_lower.get(n)
        if hit and kinds.get(hit) in ("subroutine", "function"):
            return hit
        return None

    calls = []
    for info in infos:
        for c in info.calls:
            if c.caller not in quals:
                continue
            target = ""
            if info.lang == "Fortran":
                if "%" not in c.callee:
                    target = f_resolve(c.caller, c.name) or ""
                if c.maybe and (not target or kinds.get(target) not in
                                ("function", "interface")):
                    continue  # array reference or intrinsic, not a call
            else:
                cparts = c.caller.split("::")
                cls = "::".join(cparts[:-1]) if kinds.get(c.caller) == "method" else None
                if c.this and cls:
                    target = method(cls, c.name) or ""
                elif "." not in c.callee and "->" not in c.callee:
                    if cls and "::" not in c.callee:
                        target = method(cls, c.name) or ""
                    if not target:
                        ns = cparts[:-1]
                        target = _c_lookup(c.callee, ns, quals) or ""
                    if target and kinds.get(target) not in _CALLABLE | {"typedef"}:
                        target = ""
            calls.append((c.caller, c.callee, c.name, target, c.path, c.line))

    api = [r.as_tuple() for r in rows]
    return api, imports, calls


def _c_lookup(name: str, ns: list[str], quals: set[str]) -> str | None:
    """`name` (possibly A::f) seen from namespace/class path `ns`: innermost first."""
    name = name.removeprefix("::")
    for i in range(len(ns), -1, -1):
        q = "::".join(ns[:i] + [name])
        if q in quals:
            return q
    return None
