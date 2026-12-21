"""Cada método sabe su clase (`Foo.bar` en get_context) en TS, Java, Rust y Ruby, y Java
ve los métodos sin modificador de acceso (gson: 133 que se perdían, como `doPeek`)."""
from leo_code.core.parser import extract_from_file, detect_language


def _caps(tmp_path, name, src):
    p = tmp_path / name
    p.write_text(src, encoding="utf-8")
    r = extract_from_file(str(p), detect_language(str(p)))
    r = r[0] if isinstance(r, tuple) else r
    return {(c.type, c.name): (c.properties or {}).get("class") for c in r}


def test_ts_method_has_class_but_inner_function_not(tmp_path):
    caps = _caps(tmp_path, "a.ts", "export class Foo {\n  bar(x: number) { const f = () => 1; return x }\n"
                                    "  static baz() {}\n}\nfunction free() {}\n")
    assert caps[("method", "bar")] == "Foo" and caps[("method", "baz")] == "Foo"
    assert caps[("function", "f")] is None and caps[("function", "free")] is None


def test_java_package_private_methods_and_record(tmp_path):
    caps = _caps(tmp_path, "A.java", "class Foo {\n  void bar() {\n    return foo(x);\n  }\n"
                                     "  static <T> List<T> of(T a) {\n    String s = g(a);\n  }\n"
                                     "  record R(int a) {}\n}\n")
    assert caps[("function", "bar")] == "Foo" and caps[("function", "of")] == "Foo"
    assert ("class", "R") in caps and ("function", "foo") not in caps and ("function", "g") not in caps


def test_rust_and_ruby_methods_have_class(tmp_path):
    assert _caps(tmp_path, "a.rs", "struct Foo;\nimpl Foo {\n  fn bar(&self) {}\n}\nfn free() {}\n") \
        == {("function", "bar"): "Foo", ("function", "free"): None, ("class", "Foo"): None}
    assert _caps(tmp_path, "a.rb", "class Foo\n  def bar\n  end\nend\n")[("function", "bar")] == "Foo"


def test_owner_class_review_cases(tmp_path):
    java = _caps(tmp_path, "B.java", "class Outer {\n    static final Comparator<String> CMP = new Comparator<String>() {\n"
                 "        public int compare(String a, String b) {\n            return 0;\n        }\n    };\n"
                 "    void ok() {\n    }\n}\n")
    assert java[("function", "compare")] is None and java[("function", "ok")] == "Outer"
    assert ("function", "alternate") not in _caps(tmp_path, "S.java",
                                                   "@interface S {\n    String[] alternate() default {};\n}\n")
    rs = _caps(tmp_path, "b.rs", "struct Foo;\nimpl<'a> Iterator for &'a Foo {\n    fn next(&mut self) {}\n}\n"
               "mod tests {\n    fn t() {}\n}\n")
    assert rs[("function", "next")] == "Foo" and rs[("function", "t")] is None
    rb = _caps(tmp_path, "b.rb", "module Sinatra\n  module Helpers\n    def error\n    end\n  end\nend\n")
    assert rb[("function", "error")] == "Helpers"


def test_loose_call_does_not_cross_languages():
    from leo_code.core.graphquery import GraphQuery
    from leo_code.core.parser_generic import extract_generic
    from leo_code.core.parser import extract_from_python
    py = extract_from_python("def foo():\n    pass\n\ndef caller(x):\n    x.foo()\n", "a.py")
    java = extract_generic("class J {\n    void foo() {\n    }\n}\n", "J.java", "java")
    gq = GraphQuery({c.id: c for c in py + java})
    caller = next(c for c in py if c.name == "caller")
    _, groups = gq._hop_groups(caller, strict=True)
    assert all(t.language == "python" for g in groups for t in g)


def test_java_generics_annotations_and_multiline_params(tmp_path):
    caps = _caps(tmp_path, "G.java", "class A {\n    Map<String, List<Integer>> nested(int a) {\n        return null;\n    }\n"
                 "    <T extends Comparable<T>> T gen(T a) {\n        return a;\n    }\n"
                 "    @Override String toString() {\n        return \"\";\n    }\n"
                 "    public <T> TypeAdapter<T> create(Gson gson,\n            TypeToken<T> type) {\n        return null;\n    }\n"
                 "    String s = call(a, b);\n}\n")
    for name in ("nested", "gen", "toString", "create"):
        assert caps[("function", name)] == "A", name
    assert ("function", "call") not in caps


def test_class_calls_exclude_its_methods(tmp_path):
    from leo_code.core.parser_generic import extract_generic
    for src, lang in [("class A {\n  int x = init();\n  void m() {\n    peek();\n  }\n}\n", "java"),
                      ("class A\n  X = init()\n  def m\n    peek()\n  end\nend\n", "ruby")]:
        by = {c.name: c for c in extract_generic(src, "a", lang)}
        assert by["A"].calls == ["init"] and by["m"].calls == ["peek"], lang


def test_class_calls_mask_member_columns_and_nested_classes():
    from leo_code.core.parser_generic import extract_generic
    by = lambda src, lang: {c.name: c for c in extract_generic(src, "a", lang)}
    # en la misma línea que un método, lo de después sigue siendo de la clase
    a = by("class A {\n  int x = initx();\n  void m() { fone(); } int y = gone();\n}\n", "java")
    assert a["A"].calls == ["initx", "gone"] and a["m"].calls == ["fone"]
    # la clase anidada se queda sus llamadas; la externa no las repite
    n = by("class A {\n  void m(){fone();}\n  class B {\n    int z = zzzz();\n  }\n  int w = wwww();\n}\n", "java")
    assert (n["A"].calls, n["B"].calls) == (["wwww"], ["zzzz"])
    r = by("class A\n  class B\n    foo1()\n    def n; bar1(); end\n  end\nend\n", "ruby")
    assert (r["A"].calls, r["B"].calls) == ([], ["foo1"])


def test_two_defs_on_one_line_and_fake_defs():
    from leo_code.core.parser_generic import extract_generic
    names = lambda src, lang: sorted((c.type, c.name) for c in extract_generic(src, "a", lang))
    # el método que contiene una clase anónima ya no se pierde
    j = names("class A {\n  void m() { Runnable q = new Runnable(){ public void run(){ inner(); } }; outer(); }\n}\n",
              "java")
    assert ("function", "m") in j and ("function", "run") in j
    # `def self.[]` es `[]`, no una función `self`
    assert names("class A\n  def self.[](k)\n    k\n  end\nend\n", "ruby") == [("class", "A"), ("function", "[]")]
    # `impl Trait` en un parámetro o `fn foo_impl<T>(` no son bloques impl
    rs = names("fn e(p: impl AsRef<str>) -> u8 { 1 }\nfn search_impl<M>(m: M) {}\nimpl Foo {\n    fn g(&self) {}\n}\n",
               "rust")
    assert [n for t, n in rs if t == "class"] == ["Foo"]


def test_imports_and_nested_headers_are_not_calls():
    from leo_code.core.parser_generic import extract_generic
    caps = extract_generic("package p;\nimport a.b.C;\nclass A {\n  void m() { foo(); }\n}\n", "A.java", "java")
    imp = next(c for c in caps if c.type == "module")
    assert (imp.start_line, imp.end_line, imp.calls) == (2, 2, [])
    rb = extract_generic('require "json"\nclass Foo\n  def xx\n    alias_method :a, :b\n  end\nend\n', "a.rb", "ruby")
    imp = next(c for c in rb if c.type == "module")
    assert (imp.end_line, imp.calls) == (1, [])
    src = ("class A {\n  void newFactory() {\n    Object o = new Factory() {\n      public void create(int x) {\n"
           "        build();\n      }\n    };\n  }\n  void other() {\n"
           "    Runnable r = new Runnable() { public void run() { go(); } };\n    run();\n  }\n}\n")
    by = {c.name: sorted(c.calls) for c in extract_generic(src, "A.java", "java")}
    assert by["newFactory"] == ["Factory", "build"] and "run" in by["other"]
    sc = "object P {\n  def outer = new M {\n    def flatMap[A](fa: F[A]): F[A] = fm.flatMap(fa)\n  }\n}\n"
    by = {c.name: sorted(c.calls) for c in extract_generic(sc, "a.scala", "scala")}
    assert "flatMap" in by["flatMap"]
