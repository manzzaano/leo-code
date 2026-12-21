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
