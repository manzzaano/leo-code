"""Parser genérico (Go, Java, Rust...): cuerpos, símbolos y llamadas con strings y
comentarios de por medio. Casos de un agente que probó código idiomático (21/12)."""
from leo_code.core.parser_generic import extract_generic


def _by(caps):
    out = {}
    for c in caps:
        if c.type != "module":
            out.setdefault(c.name, []).append(c)
    return out


GO = '''package main

type Server struct{ name string }

type Stack[T any] struct {
\titems []T
}

// func Fake() { not real
func (s *Server) Run() error {
\tfmt.Println("func Bogus() {")
\tx := `
func Inside() {
`
\thelper()
\treturn nil
}

func (s *Stack[T]) Push(v T) { s.items = append(s.items, v) }

func Map[T any](xs []T) []T { return xs }

func oneliner() int { return 1 }

func Run() { os.Exit(0) }

func helper() {}
'''


def test_go_strings_comments_generics_and_receivers():
    by = _by(extract_generic(GO, "main.go", "go"))
    assert "Bogus" not in by and "Inside" not in by and "Fake" not in by
    run = [c for c in by["Run"] if (c.properties or {}).get("class") == "Server"][0]
    assert (run.start_line, run.end_line) == (10, 17)
    assert run.calls[:2] == ["Println", "helper"] and "Run" not in run.calls
    assert by["Server"][0].end_line == 3 and by["Stack"][0].end_line == 7
    assert by["Push"][0].properties["class"] == "Stack" and "Map" in by
    assert by["oneliner"][0].end_line == by["oneliner"][0].start_line
    assert any((c.properties or {}).get("class") is None for c in by["Run"])


def test_long_bodies_and_many_calls_are_complete():
    body = "".join(f"\tz{i}()\n" for i in range(300))
    caps = extract_generic(f"func Long() {{\n{body}}}\n", "l.go", "go")
    long = _by(caps)["Long"][0]
    assert long.end_line == 302
    assert "z299" in long.calls and "z0" in long.calls   # en orden, sin cortar a 10


RS = '''pub mod inner {
    pub(crate) fn hidden() {}
}
pub struct Foo;
impl Foo {
    pub fn new() -> Self { Foo }
    fn run(&self) { let s = "}"; let c = '{'; helper(); println!("{}", 1); }
}
impl fmt::Display for Foo {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result { Ok(()) }
}
/* fn commented() {} */
const R: &str = r#"fn fake() {}"#;
fn helper() {}
'''


def test_rust_calls_new_impls_and_literals():
    by = _by(extract_generic(RS, "lib.rs", "rust"))
    assert "new" in by and "commented" not in by and "fake" not in by
    assert "helper" in by["run"][0].calls and "println" not in by["run"][0].calls
    assert by["run"][0].end_line == 7
    assert "fmt" not in [c.name for c in by.get("fmt", []) if c.type == "class"]
    assert any(c.type == "class" and c.start_line == 9 for c in by["Foo"])
    assert by["inner"][0].type == "class" and "pub" not in by["inner"][0].calls


JAVA = '''public class App {
    public enum Color { RED, GREEN }
    public record Point(int x, int y) {}
    public static void main(String[] args) {
        String s = """
            public void fake() {
            """;
        String b = "{";
        helper();
    }
    private static void helper() {}
}
'''


def test_java_enums_records_and_text_blocks():
    by = _by(extract_generic(JAVA, "App.java", "java"))
    assert {"Color", "Point", "main", "helper"} <= set(by) and "fake" not in by
    assert (by["main"][0].start_line, by["main"][0].end_line) == (4, 10)
    assert by["App"][0].end_line == 12


def test_annotations_and_enum_constructors_are_not_calls():
    java = 'class A {\n    @SuppressWarnings("x")\n    public void ff() { gg(); }\n    void gg() {}\n}\n'
    by = _by(extract_generic(java, "A.java", "java"))
    assert by["ff"][0].calls == ["gg"]
    # la clase no suma las llamadas de sus métodos (who_calls la listaba como llamadora)
    assert "SuppressWarnings" not in by["A"][0].calls and "gg" not in by["A"][0].calls
    rs = "fn ff() -> Option<u8> { let x = Ok(1); gg(); Some(2) }\nfn gg() {}\n"
    assert _by(extract_generic(rs, "a.rs", "rust"))["ff"][0].calls == ["gg"]


def test_headers_with_brackets_expression_bodies_and_protocols():
    rs = ("fn alpha<T>(x: [T; 3]) {\n    callz(x);\n}\nfn beta() -> [u8; 4] {\n    other();\n}\n"
          "fn it<I>(i: I) where I: Iterator<Item = u8> {\n    walk(i);\n}\n")
    by = _by(extract_generic(rs, "a.rs", "rust"))
    assert (by["alpha"][0].end_line, by["alpha"][0].calls) == (3, ["callz"])
    assert (by["beta"][0].end_line, by["beta"][0].calls) == (6, ["other"])
    assert (by["it"][0].end_line, by["it"][0].calls) == (9, ["walk"])
    cs = "class C {\n    public int Gg() => other();\n    public void Hh() { more(); }\n}\n"
    by = _by(extract_generic(cs, "c.cs", "csharp"))
    assert by["Gg"][0].calls == ["other"] and by["Gg"][0].end_line == 2
    kt = "fun alpha() = callz()\nfun beta() {\n    other()\n}\n"
    by = _by(extract_generic(kt, "a.kt", "kotlin"))
    assert by["alpha"][0].calls == ["callz"] and by["alpha"][0].end_line == 1
    sw = "protocol P {\n    func alpha(x: Int)\n    func beta()\n}\nfunc gamma() { other() }\n"
    by = _by(extract_generic(sw, "p.swift", "swift"))
    assert "gamma" not in by["alpha"][0].calls and by["alpha"][0].end_line == 2


def test_go_unnamed_receiver_and_single_quote_strings():
    by = _by(extract_generic("func (Server) Uu() {}\nfunc (*Server) Vv() {}\n", "a.go", "go"))
    assert by["Uu"][0].properties["class"] == "Server" and by["Vv"][0].properties["class"] == "Server"
    php = "<?php\nfunction alpha() {\n    $u = 'a{b';\n    callz();\n}\nfunction beta() { other(); }\n"
    by = _by(extract_generic(php, "a.php", "php"))
    assert (by["alpha"][0].end_line, by["alpha"][0].calls) == (5, ["callz"])


def test_unclosed_block_comments_are_linear():
    import time
    src = "func ff() {\n" + "/* x\n" * 20000 + "}\n"
    t = time.time()
    extract_generic(src, "a.go", "go")
    assert time.time() - t < 2


def test_raw_verbatim_heredoc_and_hash_comments():
    cs = ('public class A {\n    public void Alpha() {\n        var p = @"C:\\temp\\"; callz();\n'
          '        var q = @"say ""}"" ";\n    }\n    public void Beta() { other(); }\n}\n')
    by = _by(extract_generic(cs, "a.cs", "csharp"))
    assert (by["Alpha"][0].end_line, by["Alpha"][0].calls) == (5, ["callz"])
    cpp = 'int alpha() {\n    auto s = R"x(}{ func")x";\n    callz();\n}\nint beta() { other(); }\n'
    by = _by(extract_generic(cpp, "a.cpp", "cpp"))
    assert (by["alpha"][0].end_line, by["alpha"][0].calls) == (4, ["callz"])
    php = ("<?php\nfunction alpha() {\n    # }\n    $h = <<<EOT\n{ function fake() {\nEOT;\n"
           "    callz();\n}\nfunction beta() { other(); }\n")
    by = _by(extract_generic(php, "a.php", "php"))
    assert "fake" not in by and (by["alpha"][0].end_line, by["alpha"][0].calls) == (8, ["callz"])
    rs = 'fn alpha() {\n    let b = br#"}"#; let r = r"\\"; callz();\n}\nfn beta() { other() }\n'
    by = _by(extract_generic(rs, "a.rs", "rust"))
    assert (by["alpha"][0].end_line, by["alpha"][0].calls) == (3, ["callz"])


def test_unclosed_raw_strings_are_linear_and_heredoc_crlf():
    import time
    from leo_code.core.parser_generic import _mask
    for lang, chunk in (("cpp", 'x=R"(a;\n'), ("php", "x=<<<EOT\n"), ("rust", 'x=br#"a;\n'),
                        ("rust", 'r##"a \n')):
        t = time.time()
        _mask(chunk * 5000, lang)
        assert time.time() - t < 1, lang
    php = "<?php\r\nfunction alpha() {\r\n$h = <<<EOT\r\n{ x\r\nEOT;\r\n callz();\r\n}\r\n"
    by = _by(extract_generic(php, "a.php", "php"))
    assert (by["alpha"][0].end_line, by["alpha"][0].calls) == (7, ["callz"])
