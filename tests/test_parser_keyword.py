"""Ruby, Lua, Elixir, Julia, SQL y shell: símbolos, fin de bloque y llamadas.
Casos de un agente que probó sinatra, plug y lume (21/12): Ruby perdía casi todos los
métodos, el `end` de un `if` interno cortaba el bloque y Lua no veía `function M.f`."""
import time

from leo_code.core.parser import detect_language
from leo_code.core.parser_generic import extract_generic


def _by(src, path, lang):
    out = {}
    for c in extract_generic(src, path, lang):
        if c.type != "module":
            out.setdefault(c.name, []).append(c)
    return out


RB = '''class Foo::Bar < Base
  # def fake
  def plain(x)
    if x
      helper(x)
    end
    items.each do |i|
      puts i
    end
  end
  def self.build = new
  def ok?; true; end
  def name=(v)
    @name = v
  end
  s = "def bogus end"
  def last
    return 1 if x
    out += 'a' if x
    run_it
  end
end
'''


def test_ruby_methods_blocks_and_calls():
    by = _by(RB, "a.rb", "ruby")
    assert {"plain", "build", "ok?", "name=", "last", "Bar"} <= set(by)
    assert "fake" not in by and "bogus" not in by and "self." not in by
    span = {n: (c[0].start_line, c[0].end_line) for n, c in by.items()}
    assert span["plain"] == (3, 10) and span["build"] == (11, 11) and span["ok?"] == (12, 12)
    assert span["name="] == (13, 15) and span["last"] == (17, 21) and span["Bar"] == (1, 22)
    assert by["plain"][0].calls == ["helper", "each"] and "run_it" in by["last"][0].calls
    assert "plain" not in by["Bar"][0].calls   # la cabecera `def plain(x)` no es una llamada


LUA = '''local M = {}
function M.f(a)
  if a then
    return go(a)
  end
end
function M:m() return 1 end
local function loc(x)
  for i = 1, 3 do
    work(i)
  end
  -- function fake(x)
  local s = "function bogus(x)"
end
M.h = function(y) return y end
return M
'''


def test_lua_module_functions_and_masking():
    by = _by(LUA, "a.lua", "lua")
    assert "fake" not in by and "bogus" not in by
    assert (by["f"][0].start_line, by["f"][0].end_line, by["f"][0].properties["class"]) == (2, 6, "M")
    assert by["m"][0].end_line == 7 and by["h"][0].properties["class"] == "M"
    assert (by["loc"][0].end_line, by["loc"][0].calls) == (14, ["work"])


EX = '''defmodule A.B do
  def pub(x) do
    case x do
      1 -> helper(x)
    end
  end
  defp priv(x), do: x + 1
  defp multi(%{
         a: 1
       }) do
    other()
  end
  defp short(a),
    do: shorty(a)
end
'''


def test_elixir_defp_short_forms_and_multiline_heads():
    by = _by(EX, "a.ex", "elixir")
    span = {n: (c[0].start_line, c[0].end_line) for n, c in by.items()}
    assert span["pub"] == (2, 6) and span["priv"] == (7, 7) and span["multi"] == (8, 12)
    assert span["short"] == (13, 14) and span["B"] == (1, 15)


JL = '''module M
function f(x)
    if x > 1
        go(x)
    end
    y = a[end]
end
h(x) = x + 1
mutable struct S
    a::Int
end
function Base.show(io, s)
    print(io, s)
end
end
'''


def test_julia_indexing_end_short_functions_and_qualified():
    by = _by(JL, "a.jl", "julia")
    span = {n: (c[0].start_line, c[0].end_line) for n, c in by.items()}
    assert span["f"] == (2, 7) and span["h"] == (8, 8) and span["S"] == (9, 11)
    assert span["show"] == (12, 14) and by["show"][0].properties["class"] == "Base"
    assert span["M"] == (1, 15)


def test_sql_schema_procedures_dollar_bodies_and_tables():
    sql = ('CREATE OR REPLACE FUNCTION public.foo(a int) RETURNS int AS $$\nBEGIN\n  RETURN a;\n'
           'END;\n$$ LANGUAGE plpgsql;\ncreate table if not exists t (\n  id int\n);\n'
           'CREATE PROCEDURE p() BEGIN CALL other(); END;\n')
    by = _by(sql, "a.sql", "sql")
    assert (by["foo"][0].start_line, by["foo"][0].end_line) == (1, 5)
    assert (by["t"][0].type, by["t"][0].end_line) == ("class", 8)
    assert by["p"][0].calls == ["other"]


def test_shell_function_forms_strings_and_calls():
    sh = ('#!/bin/bash\nfunction bar {\n  echo "x {"\n  helper arg\n}\nbaz() {\n  local n=${#1}\n'
          '  run_it "$@" | grep x\n}\nfunction qux() { other; }\n')
    by = _by(sh, "a.sh", "shell")
    assert (by["bar"][0].end_line, by["bar"][0].calls) == (5, ["helper"])
    assert (by["baz"][0].end_line, by["baz"][0].calls) == (9, ["run_it", "grep"])
    assert by["qux"][0].calls == ["other"]


def test_unclosed_blocks_are_linear():
    for lang, chunk in (("ruby", "def f\n  if x\n"), ("lua", "function f()\n  if x then\n"),
                        ("elixir", "def f(x) do\n"), ("julia", "function f()\n")):
        t = time.time()
        extract_generic(chunk * 5000, "a", lang)
        assert time.time() - t < 2, lang


def test_ruby_build_files_are_ruby():
    for name in ("Gemfile", "Rakefile", "x.rake", "x.gemspec", "config.ru"):
        assert detect_language(name) == "ruby"


def test_sql_many_statements_is_linear():
    for chunk in ("CREATE PROCEDURE p() BEGIN\n", "CREATE FUNCTION f() AS $$\n",
                  "CREATE PROCEDURE p() BEGIN\n  CALL x();\nEND;\n"):
        t = time.time()
        extract_generic(chunk * 5000, "a.sql", "sql")
        assert time.time() - t < 2, chunk


def _spans(src, lang):
    return {(c.name, c.start_line, c.end_line) for c in extract_generic(src, "a", lang)}


def test_ruby_literals_and_hash_keys_do_not_break_blocks():
    src = ("def a\n  link_to 'x', class: 'foo'\n  validates :x,\n    if: :ok\n  y = 1<<SHIFT\n"
           "  z = %q{ end }\n  n = x =~ /end/\n  %w[a#b].each do |q|\n  end\nend\ndef b\nend\n")
    assert {("a", 1, 10), ("b", 11, 12)} <= _spans(src, "ruby")


def test_ruby_operator_and_receiver_defs():
    names = {n for n, _, _ in _spans("class A\n  def ==(o)\n  end\n  def [](k)\n  end\n"
                                     "  def obj.foo\n  end\nend\n", "ruby")}
    assert {"==", "[]", "foo"} <= names


def test_elixir_sigils_and_bang_calls():
    caps = extract_generic("defmodule M do\n  def a do\n    x = ~r/ do /\n    s = ~s(end do)\n"
                           "    valid?(x)\n  end\n  alias A.B.{X,Y}\nend\n", "a", "elixir")
    a = next(c for c in caps if c.name == "a")
    assert (a.start_line, a.end_line) == (2, 6) and "valid?" in a.calls
    assert all(c.name for c in caps)


def test_julia_multiline_signature_and_short_form():
    assert {("f", 1, 4), ("g", 5, 6)} <= _spans("function f(a,\n   b)\n  push!(a, b)\nend\n"
                                                 "g(x) =\n    x + 1\n", "julia")


def test_shell_heredoc_brace():
    assert ("f", 1, 6) in _spans("f() {\n  cat <<EOF\n }\nEOF\n  echo hi\n}\n", "shell")


def test_shell_arithmetic_shift_is_not_heredoc():
    for expr in ("$((1<<2))", "$(( 1 << 3 ))", "$((a<<b))", "((x = 1<<n))"):
        spans = _spans("a() {\n  x=" + expr + "\n  echo $x\n}\nb() {\n  echo hi\n}\n", "shell")
        assert {("a", 1, 4), ("b", 5, 7)} <= spans, expr


def test_ruby_endless_operator_def():
    assert ("==", 2, 2) in _spans("class V\n  def ==(o) = x == o\n  def <<(o)\n    1\n  end\nend\n", "ruby")


def test_julia_ternary_and_blank_continuation():
    assert ("f", 1, 3) in _spans("f(x) = x < 0 ?\n\n  5 : 6\ng() = 1\n", "julia")
