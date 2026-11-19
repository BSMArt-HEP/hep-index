"""Tests for hep_index.tsast (C/C++/Fortran via tree-sitter) and its use by the
indexer and server. Skipped when the optional tree-sitter extra is missing."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("tree_sitter")
pytest.importorskip("tree_sitter_cpp")
pytest.importorskip("tree_sitter_fortran")

from hep_index import registry, tsast  # noqa: E402
from hep_index.server import (call_graph_impl, find_symbol_impl,  # noqa: E402
                              index_codebase_impl, outline_impl)

HEADER = '''// Event generation interface.
#include <vector>
#include "util/Tools.h"
namespace Gen {
/// Base of all generators.
class Base { public: virtual void init(); };
/// Generates events.
template <class T> class Engine : public Base {
public:
  /// Build an engine.
  Engine(int seed = 0);
  /// Next event; false at the end.
  virtual bool next(int n, double* w = nullptr) const override;
  static int count;   ///< engines alive
  int size() { return helper(1) + this->tick(); }
  void tick(double);
  virtual void reset() = 0;
private:
  int secret_;
};
int helper(int);
}
#define SQR(x) ((x)*(x))
typedef struct { int a; double b; } Pair;
using Vec = std::vector<double>;
enum Color { red, green };
'''
SOURCE = '''#include "Gen/Engine.h"
namespace Gen {
// Square plus one.
int helper(int k) { return SQR(k) + 1; }
}
/// Advance.
bool Gen::Engine::next(int n, double* w) const {
  rng->draw(); log.write(); Gen::helper(n); tick(); return true; }
void Gen::Engine::tick(double y) { next(1, 0); }
static void local() { Gen::helper(2); auto* e = new Base(); }
'''
TOOLS = "int toolf(void);\n"
FORTRAN = '''Module Control
Use Precision, Only: dp
Implicit None
Integer, Parameter :: n = 3   ! number of things
Real(dp), Private :: hidden
Type :: Particle
  Real(dp) :: m
Contains
  Procedure :: mass => particle_mass
End Type
Type, Extends(Particle) :: Boson
  Integer :: spin
End Type
Interface Calc
  Module Procedure Calc_r, Calc_c
End Interface
Contains
Subroutine Calc_r(m0, kont, x)
!---------------
! Computes a thing.
!---------------
Implicit None
Real(dp), Intent(in) :: m0
Integer, Intent(inout) :: kont
Real(dp), Optional :: x(3)
Call Helper(m0)
x = Fun(m0) + arr(1) + sqrt(m0)
Call obj%go()
End Subroutine Calc_r
Subroutine Calc_c(m0)
Complex(dp) :: m0
End Subroutine
Real(dp) Function Fun(a)
Real(dp) :: a
Fun = 2*a
End Function Fun
End Module Control
Program Main
Use Control
Call CALC(1._dp, k)
End Program Main
Subroutine Helper(a)
Real(8) a
End
'''
PRECISION = '''Module Precision
Integer, Parameter :: dp = 8
End Module Precision
'''
FIXED = '''C     Old style routine
      SUBROUTINE OLD(A,B)
      DOUBLE PRECISION A,B
      CALL HELPER(A,
     +         B)
      END
'''
PREPROC = '''#ifdef SEESAW
Subroutine RGE_seesaw(x)
#else
Subroutine RGE(x)
#endif
Real(8) :: x
End Subroutine
'''


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "code"
    write(root, {"include/Gen/Engine.h": HEADER, "src/Engine.cc": SOURCE,
                 "include/util/Tools.h": TOOLS, "f/control.f90": FORTRAN,
                 "f/precision.f90": PRECISION, "f/old.f": FIXED,
                 "f/rges.F90": PREPROC})
    return root


def linked(root: Path, rels: list[str]):
    infos = [tsast.extract_file(root, r) for r in rels]
    api, imps, calls = tsast.link(infos, rels)
    rows = {}
    for a in api:
        rows.setdefault(a[0], []).append(a)
    return infos, rows, imps, calls


def one(rows, q):
    [r] = rows[q]
    return {"qualname": r[0], "name": r[1], "kind": r[2], "path": r[3],
            "line": r[4], "parent": r[6], "signature": r[7], "doc": r[8],
            "bases": json.loads(r[9]), "decorators": json.loads(r[10]),
            "value": r[11], "lang": r[12], "defined_at": r[13]}


ALL = ["include/Gen/Engine.h", "src/Engine.cc", "include/util/Tools.h",
       "f/control.f90", "f/precision.f90", "f/old.f", "f/rges.F90"]


def test_language_of():
    assert tsast.language_of("a/b.cc") == "C++"
    assert tsast.language_of("a/b.C") == "C++"
    assert tsast.language_of("a/b.c") == "C"
    assert tsast.language_of("a/b.F90") == "Fortran"
    assert tsast.language_of("a/b.f") == "Fortran"
    assert tsast.language_of("a/b.py") is None


def test_cpp_classes_docs_and_members(tree):
    infos, rows, _, _ = linked(tree, ALL)
    assert all(i.clean for i in infos)
    eng = one(rows, "Gen::Engine")
    assert eng["kind"] == "class" and eng["lang"] == "C++"
    assert eng["bases"] == ["Base"]
    assert eng["doc"] == "Generates events."          # doc above template<>
    assert eng["signature"] == "template <class T> (int seed = 0)"  # constructor
    cnt = one(rows, "Gen::Engine::count")
    assert cnt["kind"] == "attribute" and cnt["decorators"] == ["static"]
    assert cnt["doc"] == "engines alive"               # trailing ///<
    assert one(rows, "Gen::Engine::size")["doc"] == ""  # not the line above's ///<
    assert one(rows, "Gen::Engine::secret_")["decorators"] == ["private"]
    assert "pure" in one(rows, "Gen::Engine::reset")["decorators"]
    pair = one(rows, "Pair")                            # typedef struct {..} Pair
    assert pair["kind"] == "struct"
    assert one(rows, "Pair::b")["signature"] == ": double"
    assert one(rows, "SQR")["kind"] == "macro"
    assert one(rows, "SQR")["value"] == "((x)*(x))"
    assert one(rows, "Vec")["signature"] == "= std::vector<double>"
    assert "red" in one(rows, "Color")["value"]
    f = one(rows, "include/Gen/Engine.h")
    assert f["kind"] == "file" and f["doc"] == "Event generation interface."


def test_cpp_declaration_definition_pairing(tree):
    _, rows, _, _ = linked(tree, ALL)
    nxt = one(rows, "Gen::Engine::next")               # one row, at the declaration
    assert nxt["kind"] == "method" and nxt["path"] == "include/Gen/Engine.h"
    assert nxt["defined_at"] == "src/Engine.cc:7-8"
    assert nxt["signature"] == ("(int n, double* w = nullptr) const override"
                                " -> bool")
    assert nxt["decorators"] == ["virtual", "override"]
    assert nxt["doc"] == "Next event; false at the end."
    hlp = one(rows, "Gen::helper")
    assert hlp["defined_at"] == "src/Engine.cc:4-4"
    assert hlp["doc"] == "Square plus one."            # from the definition
    assert "declaration_only" in one(rows, "Gen::Base::init")["decorators"]
    assert "declaration_only" in one(rows, "toolf")["decorators"]
    assert "declaration_only" not in one(rows, "Gen::Engine::reset")["decorators"]
    assert one(rows, "local")["decorators"] == ["static"]


def test_cpp_includes_and_calls(tree):
    _, _, imps, calls = linked(tree, ALL)
    assert ("src/Engine.cc", "Gen/Engine.h", "include/Gen/Engine.h", 1) in imps
    assert ("include/Gen/Engine.h", "vector", "<vector>", 2) in imps
    assert ("include/Gen/Engine.h", "util/Tools.h", "include/util/Tools.h", 3) in imps
    got = {(c[0], c[1], c[3]) for c in calls}
    assert ("Gen::Engine::size", "this->tick", "Gen::Engine::tick") in got
    assert ("Gen::Engine::size", "helper", "Gen::helper") in got  # namespace lookup
    assert ("Gen::Engine::next", "tick", "Gen::Engine::tick") in got  # bare method
    assert ("Gen::Engine::next", "Gen::helper", "Gen::helper") in got
    assert ("Gen::Engine::next", "rng->draw", "") in got      # receiver unknown
    assert ("Gen::Engine::next", "log.write", "") in got
    assert ("Gen::helper", "SQR", "SQR") in got               # macro
    assert ("local", "Base", "") in got                       # new Base: not Gen::Base
    assert ("Gen::Engine::tick", "next", "Gen::Engine::next") in got


def test_fortran_units_signatures_docs(tree):
    infos, rows, imps, _ = linked(tree, ALL)
    mod = one(rows, "Control")
    assert mod["kind"] == "module" and mod["lang"] == "Fortran"
    calc = one(rows, "Control::Calc_r")
    assert calc["kind"] == "subroutine" and calc["parent"] == "Control"
    assert calc["signature"] == ("(m0: Real(dp), Intent(in), kont: Integer,"
                                 " Intent(inout), x: Real(dp), Optional)")
    assert "Computes a thing." in calc["doc"]
    assert one(rows, "Control::Fun")["signature"] == "(a: Real(dp)) -> Real(dp)"
    n = one(rows, "Control::n")
    assert n["kind"] == "variable"
    assert n["signature"] == ": Integer, Parameter = 3"
    assert n["doc"] == "number of things"
    assert "Control::hidden" not in rows                       # private
    assert one(rows, "Control::Boson")["bases"] == ["Particle"]
    assert one(rows, "Control::Particle::mass")["signature"] == "=> particle_mass"
    assert one(rows, "Control::Calc")["value"] == "Calc_r, Calc_c"
    assert one(rows, "Main")["kind"] == "program"
    assert ("Control", "Precision", "Precision", 2) in imps


def test_fortran_calls(tree):
    _, _, _, calls = linked(tree, ALL)
    got = {(c[0], c[1], c[3]) for c in calls}
    assert ("Control::Calc_r", "Helper", "Helper") in got       # external
    assert ("Control::Calc_r", "Fun", "Control::Fun") in got    # function in expression
    assert ("Control::Calc_r", "obj%go", "") in got
    assert ("Main", "CALC", "Control::Calc") in got             # case-insensitive, use
    assert ("OLD", "HELPER", "Helper") in got
    names = {c[1] for c in calls}
    assert "arr" not in names and "sqrt" not in names           # arrays / intrinsics


def test_fixed_form_and_preprocessor(tree):
    infos, rows, _, _ = linked(tree, ALL)
    old = one(rows, "OLD")
    assert old["line"] == 2 and old["doc"] == "Old style routine"
    assert old["signature"] == "(A: DOUBLE PRECISION, B: DOUBLE PRECISION)"
    by_path = {i.path: i for i in infos}
    assert by_path["f/old.f"].clean and by_path["f/rges.F90"].clean
    assert "RGE_seesaw" in rows and "RGE" not in rows           # first branch kept
    assert one(rows, "RGE_seesaw")["line"] == 2


def test_first_branch_keeps_lines():
    src = "a\n#if 0\nb\n#else\nc\n#endif\n#ifdef X\nd\n#elif Y\ne\n#endif\nf"
    out = tsast._first_branch(src, "//")
    lines = out.split("\n")
    assert len(lines) == len(src.split("\n"))
    kept = [ln for ln in lines if ln and not ln.startswith("//")]
    assert kept == ["a", "c", "d", "f"]


def test_fixed_to_free_keeps_lines():
    out = tsast._fixed_to_free("C c\n      X = 1 ! note\n     1   + 2\n")
    lines = out.split("\n")
    assert lines[0].startswith("!")
    assert lines[1] == "      X = 1 & ! note"
    assert lines[2].startswith("     &")


# ------------------------------------------------------- indexer + server

@pytest.fixture
def code(tmp_path, monkeypatch, tree):
    monkeypatch.setenv("HEP_INDEX_CONFIG", str(tmp_path / "reg.toml"))
    monkeypatch.setenv("HEP_INDEX_CACHE", str(tmp_path / "cache"))
    index_codebase_impl(str(tree), "code", "1.0")
    return tree


def test_index_tables(code):
    [e] = registry.resolve("code")
    con = sqlite3.connect(registry.index_dir(e) / "index.db")
    langs = dict(con.execute("SELECT lang, COUNT(*) FROM py_api GROUP BY lang"))
    assert set(langs) == {"C++", "Fortran"}
    sym = con.execute("SELECT language, signature FROM symbols WHERE name = 'next'"
                      ).fetchall()
    assert sym == [("C++", "(int n, double* w = nullptr) const override -> bool")]
    files = dict(con.execute("SELECT path, language FROM files"))
    assert files["f/old.f"] == "Fortran" and files["src/Engine.cc"] == "C++"
    con.close()


def test_server_find_symbol_and_outline(code):
    [hit] = find_symbol_impl("Gen::Engine::next", codebase="code")
    assert hit["language"] == "C++"
    assert hit["defined_at"] == str(code / "src/Engine.cc") + ":7-8"
    [hit] = find_symbol_impl("Engine::next", codebase="code")   # :: suffix
    assert hit["qualname"] == "Gen::Engine::next"
    [ns] = outline_impl("Gen", codebase="code")                  # namespace, 2 files
    assert ns["kind"] == "namespace"
    assert {m["name"] for m in ns["members"]} == {"Base", "Engine", "helper"}
    [cls] = outline_impl("Gen::Engine", codebase="code")
    names = [m["name"] for m in cls["members"]]
    assert "secret_" not in names and "next" in names
    nxt = next(m for m in cls["members"] if m["name"] == "next")
    assert nxt["defined_at"] == "src/Engine.cc:7-8"
    [cls] = outline_impl("Gen::Engine", codebase="code", include_private=True)
    assert "secret_" in [m["name"] for m in cls["members"]]
    [f] = outline_impl("src/Engine.cc", codebase="code")         # a file by path
    assert f["kind"] == "file" and f["imports"] == ["include/Gen/Engine.h"]
    [m] = outline_impl("control", codebase="code")               # Fortran, any case
    assert m["qualname"] == "Control" and m["language"] == "Fortran"
    assert "Calc_r" in [x["name"] for x in m["members"]]
    [base] = outline_impl("Gen::Base", codebase="code")
    assert [s["qualname"] for s in base["subclasses"]] == ["Gen::Engine"]


def test_server_call_graph(code):
    [cg] = call_graph_impl("Gen::Engine::tick", codebase="code")
    callers = {c["caller"] for c in cg["called_by"]}
    assert callers == {"Gen::Engine::size", "Gen::Engine::next"}
    [cg] = call_graph_impl("Gen::Engine::next", codebase="code", direction="calls")
    assert {c["callee"] for c in cg["calls"]} >= {"rng->draw", "Gen::helper"}
    # Fortran: bare name, case-insensitive; also finds C++ `helper` (not Helper)
    hits = call_graph_impl("helper", codebase="code", direction="callers")
    by_q = {h["qualname"]: h for h in hits}
    assert {c["caller"] for c in by_q["Helper"]["called_by"]} == \
        {"Control::Calc_r", "OLD"}
    assert "Gen::helper" in by_q
    # a generic interface call counts as a possible caller of each specific
    [cg] = call_graph_impl("calc_r", codebase="code", direction="callers")
    assert [c["caller"] for c in cg["possible_callers"]] == ["Main"]


def test_server_reads_index_without_lang_column(code, monkeypatch):
    """An index built before tsast (no lang/defined_at) still serves Python."""
    [e] = registry.resolve("code")
    db = registry.index_dir(e) / "index.db"
    con = sqlite3.connect(db)
    con.execute("DELETE FROM py_api WHERE lang != 'Python'")
    con.execute("INSERT INTO py_api VALUES ('m', 'm', 'module', 'm.py', 1, 3, '',"
                " '', 'Doc.', '[]', '[]', '', 'Python', '')")
    con.execute("INSERT INTO py_api VALUES ('m.f', 'f', 'function', 'm.py', 2, 3,"
                " 'm', '()', '', '[]', '[]', '', 'Python', '')")
    con.execute("ALTER TABLE py_api DROP COLUMN defined_at")
    con.execute("ALTER TABLE py_api DROP COLUMN lang")
    con.commit()
    con.close()
    [o] = outline_impl("m", codebase="code")
    assert o["language"] == "Python" and o["members"][0]["name"] == "f"
