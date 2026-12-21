"""C#, Kotlin, Swift, PHP, Scala y Dart con repos reales (MediatR, moshi, Alamofire,
guzzle, args, 21/12): se perdían los métodos con genéricos, parámetros en varias líneas,
modificadores como `override`, extensiones de Kotlin y casi todo Dart."""
from leo_code.core.parser_generic import extract_generic


def _f(src, lang):
    return {(c.name, (c.properties or {}).get("class")) for c in extract_generic(src, "a", lang)
            if c.type == "function"}


def test_csharp():
    got = _f("public class P\n{\n    public Task Publish<T>(T n)\n    {\n    }\n"
             "    public override string ToString() => \"\";\n"
             "    public abstract Task Handle(INotification n,\n        IServiceProvider s);\n"
             "    void Local(int a)\n    {\n        Foo(a);\n    }\n}\n", "csharp")
    assert {("Publish", "P"), ("ToString", "P"), ("Handle", "P"), ("Local", "P")} <= got
    assert not any(n == "Foo" for n, _ in got)


def test_kotlin():
    got = _f("object O {\n    fun <T> gen(a: T) {\n    }\n    fun Any.asDouble(): Double = 1.0\n"
             "    private infix fun List<Km>.valueEquals(o: List<Km>): Boolean {\n        return true\n    }\n"
             "    fun multi(\n        a: Int,\n    ) {\n    }\n}\n", "kotlin")
    assert {("gen", "O"), ("asDouble", "O"), ("valueEquals", "O"), ("multi", "O")} <= got


def test_swift_extension_owner_and_generics():
    got = _f("extension Request {\n    public func stream<Value: Decodable>(\n        of type: Value.Type\n    ) {\n    }\n}\n",
             "swift")
    assert ("stream", "Request") in got


def test_php_trait_and_multiline_params():
    got = _f("<?php\ntrait T {\n    private static function isValid(\n        string $a\n    ): bool {\n    }\n}\n"
             "$x = new class extends Foo {};\n", "php")
    assert ("isValid", "T") in got
    assert "extends" not in {c.name for c in extract_generic("<?php\n$x = new class extends Foo {};\n", "a", "php")}


def test_dart_methods_any_return_type():
    got = _f("class C {\n  FutureOr<T>? run() {\n  }\n  String _wrap(String t, {int? h}) => t;\n"
             "  void go() {\n    foo(x);\n    if (a) {\n    }\n  }\n}\n", "dart")
    assert {("run", "C"), ("_wrap", "C"), ("go", "C")} <= got
    assert not any(n in ("foo", "if") for n, _ in got)


def _s(src, lang):
    return {(c.type, c.name, c.start_line, c.end_line, (c.properties or {}).get("class"))
            for c in extract_generic(src, "a", lang)}


def test_review_signature_without_body_ends_at_its_last_line():
    k = _s("interface I {\n    fun x(\n        a: Int\n    )\n    fun y()\n}\nfun f(\n a: Int,\n b: Int\n): Int = a +\n b\n",
           "kotlin")
    assert {("function", "x", 2, 4, "I"), ("function", "y", 5, 5, "I"), ("function", "f", 7, 11, None)} <= k
    sw = _s("protocol P {\n    func a(x: Int) -> Int\n    var y: Int { get }\n    func c(\n        x: Int\n    ) -> Int\n}\n",
            "swift")
    assert {("function", "a", 2, 2, "P"), ("function", "c", 4, 6, "P")} <= sw


def test_review_nested_parens_and_fake_class_names():
    assert any(c[1] == "f" for c in _s("func f(cb: (@Sendable (Int) -> Void)?) {\n}\nlet s = #\"enum admin\"#\n", "swift"))
    names = {c[1] for c in _s("class A {\n    void M() {\n        foreach (var @interface in xs) { }\n"
                              "        foreach (var record in xs) { }\n    }\n}\n", "csharp")}
    assert "in" not in names
    php = {c[1] for c in _s("<?php\nforeach ($enum as $v) {}\n$sig = 'x\nenum even if\n';\n"
                            "function f($x = array(array(1))) {\n}\n", "php")}
    assert php == {"f"}
    dart = _s("extension on String {\n  int get g => 1;\n}\nabstract mixin class X {\n"
              "  core$_.bool equals(int a) {\n  }\n}\n", "dart")
    assert {c[1] for c in dart} == {"g", "X", "equals"}
    assert ("function", "f", 2, 2, "O") in _s("object O {\n  def f[F[_]: Monad](x: F[Int]): F[Int] = x\n}\n", "scala")


def test_review_csharp_repeated_modifiers_is_linear():
    import time
    t = time.time()
    extract_generic("public " * 20000, "a", "csharp")
    assert time.time() - t < 2


def test_same_line_class_and_method_backticks_and_keyword_names():
    assert ("function", "x", 1, 1, "I") in _s("interface I { fun x() }\n", "kotlin")
    assert ("class", "S", 1, 1, None) in _s("struct S: P { func f() {} }\n", "swift")
    assert "func" not in {c[1] for c in _s("class P {\n    class func canInit(x: Int) -> Bool {\n    }\n}\n", "swift")}
    k = _s("class T {\n  @Test fun `returns 200 when ok`() {\n    foo()\n  }\n}\n", "kotlin")
    assert ("function", "returns 200 when ok", 2, 4, "T") in k
    php = {c[1] for c in _s("<?php\nclass P {\n  public function catch($e) {\n  }\n}\nif ($a) {}\n", "php")}
    assert php == {"P", "catch"}


def test_masking_interpolation_nested_comments_raw_strings():
    from leo_code.core.parser_generic import extract_generic
    def spans(src, lang):
        return {c.name: (c.start_line, c.end_line, sorted(c.calls)) for c in extract_generic(src, "a", lang)}
    kt = spans('class A {\n  fun a() {\n    val s = "x ${if (b) "}" else "y"} z"\n    one()\n  }\n'
               '  fun b() { two() }\n}\n', "kotlin")
    assert kt["a"] == (2, 5, ["one"]) and kt["A"][2] == []
    sw = spans('class A {\n  func a() {\n    let s = "x \\(d["}"]!) z"\n    one()\n  }\n}\n', "swift")
    assert sw["a"] == (2, 5, ["one"])
    da = spans('class A {\n  void a() {\n    var s = "x ${m["}"]} z";\n    one();\n  }\n}\n', "dart")
    assert da["a"] == (2, 5, ["one"])
    rs = spans("/* a /* nested */ fn fake() { } */\nfn real() {\n    one();\n}\n", "rust")
    assert set(rs) == {"real"}
    cs = spans('class A {\n  void N() { var r = """\n  } "quoted" {\n  """; two(); }\n}\n', "csharp")
    assert cs["N"] == (2, 4, ["two"])


def test_expression_bodies_that_open_a_block():
    from leo_code.core.parser_generic import extract_generic
    def spans(src, lang):
        return {c.name: (c.start_line, c.end_line, sorted(c.calls)) for c in extract_generic(src, "a", lang)}
    sc = spans("class A {\n  def a() = {\n    one()\n  }\n  def b(): Int = two()\n  def c() =\n    three()\n}\n",
               "scala")
    assert (sc["a"], sc["b"], sc["c"], sc["A"][2]) == ((2, 4, ["one"]), (5, 5, ["two"]), (6, 7, ["three"]), [])
    kt = spans("class A {\n  fun a() = run {\n    one()\n  }\n  fun b() = two()\n}\n", "kotlin")
    assert (kt["a"], kt["b"]) == ((2, 4, ["one", "run"]), (5, 5, ["two"]))


def test_masking_is_linear_on_unclosed_nested_comments():
    import time
    from leo_code.core.parser_generic import _mask
    t = time.perf_counter()
    _mask("/* " + "a /* b " * 50000, "rust")   # antes: 85 s
    _mask('"' + "${" * 50000, "kotlin")
    assert time.perf_counter() - t < 5


def test_review_b5390d8_interpolated_lambdas_chains_and_unclosed_strings():
    import time
    from leo_code.core.parser_generic import extract_generic, _mask
    def spans(src, lang):
        return {c.name: (c.start_line, c.end_line, sorted(c.calls)) for c in extract_generic(src, "a", lang)}
    kt = spans('class A {\n fun f() {\n  val a = "${m.map { "}" }}"\n  gone()\n }\n fun h() { ione() }\n}\n', "kotlin")
    assert kt["f"] == (2, 5, ["gone"]) and kt["h"] == (6, 6, ["ione"])
    sw = spans('class A {\n func f() {\n  let a = "\\(x.map { "}" })"\n  gone()\n }\n}\n', "swift")
    assert sw["f"] == (2, 5, ["gone"])
    for src in ("fun f() = if (a) {\n bone()\n} else {\n cone()\n}\nfun z() { yone() }\n",
                "fun f() = a.b {\n bone()\n}.d {\n cone()\n}\nfun z() { yone() }\n",
                "fun f() = try {\n bone()\n} catch (e: E) {\n cone()\n}\nfun z() { yone() }\n"):
        k = spans(src, "kotlin")
        assert k["f"] == (1, 5, ["bone", "cone"]) and k["z"] == (6, 6, ["yone"]), src
    t = time.perf_counter()
    for lang in ("kotlin", "swift", "dart"):
        _mask('"\\' * 20000, lang)
        _mask('"${' + '"\\' * 20000, lang)
    assert time.perf_counter() - t < 3   # antes: 44 s


def test_scala_defs_without_parens():
    from leo_code.core.parser_generic import extract_generic
    src = ("object O {\n  def size = {\n    compute()\n  }\n  def name: String = build()\n"
           "  override def toString = render()\n  def isEmpty: Boolean\n  val x = 3\n}\n")
    by = {c.name: (c.start_line, c.end_line, sorted(c.calls)) for c in extract_generic(src, "a", "scala")}
    assert by["size"] == (2, 4, ["compute"]) and by["name"] == (5, 5, ["build"])
    assert by["toString"] == (6, 6, ["render"]) and by["isEmpty"] == (7, 7, []) and by["O"][2] == []


def test_expression_bodies_one_line_blocks_and_tails():
    from leo_code.core.parser_generic import extract_generic
    def spans(src, lang):
        return {c.name: (c.start_line, c.end_line, sorted(c.calls)) for c in extract_generic(src, "a", lang)}
    k = spans("fun f() = if (a) { bone() }\n else { cone() }\nfun z() { yone() }\n", "kotlin")
    assert k["f"] == (1, 2, ["bone", "cone"]) and k["z"] == (3, 3, ["yone"])
    k = spans("fun b() = listOf(1).map { it } + other()\nfun z() { yone() }\n", "kotlin")
    assert k["b"] == (1, 1, ["listOf", "map", "other"])
    s = spans("object O {\n  def f = try { aone() }\n  finally { bone() }\n  def z = zone()\n}\n", "scala")
    assert s["f"] == (2, 3, ["aone", "bone"]) and s["O"][2] == []


def test_scala_operator_and_backtick_defs():
    from leo_code.core.parser_generic import extract_generic
    src = ("class V {\n  def +(o: V): V = add(o)\n  def ==(o: Any): Boolean = same(o)\n"
           "  def `type`: String = kind()\n  def unary_- : V = neg()\n  def name_=(n: String) = setName(n)\n}\n")
    by = {c.name: sorted(c.calls) for c in extract_generic(src, "a", "scala")}
    assert by == {"+": ["add"], "==": ["same"], "type": ["kind"], "unary_-": ["neg"], "name_=": ["setName"], "V": []}


def test_dart_function_typed_returns():
    from leo_code.core.parser_generic import extract_generic
    src = ("class A {\n  int Function(int) adder(int n) {\n    return makeAdder(n);\n  }\n"
           "  void Function()? cb(String s) => pick(s);\n}\n")
    by = {c.name: (c.start_line, c.end_line, sorted(c.calls)) for c in extract_generic(src, "a", "dart")}
    assert by == {"adder": (2, 4, ["makeAdder"]), "cb": (5, 5, ["pick"]), "A": (1, 6, [])}


def test_review_b14ee6e_initializer_calls_and_outer_else():
    from leo_code.core.parser_generic import extract_generic
    def spans(src, lang):
        return {c.name: (c.start_line, c.end_line, sorted(c.calls)) for c in extract_generic(src, "a", lang)}
    sc = spans("class Outer {\n  lazy val xx = registerThing(new Runnable { def runIt() = { callM() } })\n"
               "  val yy = 1\n}\n", "scala")
    assert sc["Outer"][2] == ["registerThing"] and sc["runIt"][2] == ["callM"]
    kt = spans("class Outer {\n  val w = initW(fun mm2() { callN() })\n}\n", "kotlin")
    assert kt["Outer"][2] == ["initW"]
    js = spans("if (cond) function firstFn() { callA(); }\nelse other();\nfunction secondFn() { callB(); }\n",
               "javascript")
    assert js["firstFn"] == (1, 1, ["callA"])


def test_multiline_interpolation():
    import time
    from leo_code.core.parser_generic import extract_generic, _mask
    src = ('class A {\n  fun f() {\n    require(x) {\n      "Bad: \\"${input.substring(\n        a + 1,\n'
           '        b,\n      )}\\""\n    }\n    tail()\n  }\n  fun g() { gone() }\n}\n')
    by = {c.name: (c.start_line, c.end_line) for c in extract_generic(src, "a", "kotlin")}
    assert by["f"] == (2, 10) and by["g"] == (11, 11)
    t = time.perf_counter()
    for lang in ("kotlin", "swift", "dart"):
        _mask('"${' + "x\n" * 100000, lang)
        _mask('"${(\n' * 30000, lang)
    assert time.perf_counter() - t < 5


def test_review_45a458f_generic_eq_and_annotations():
    from leo_code.core.parser_generic import extract_generic
    def spans(src, lang):
        return {c.name: (c.start_line, c.end_line, sorted(c.calls)) for c in extract_generic(src, "a", lang)}
    k = spans("class C {\n fun f(): List<Int>= if (c) {\n aone()\n } else {\n bone()\n }\n fun g(){cone()}\n}\n", "kotlin")
    assert k["f"] == (2, 6, ["aone", "bone"]) and k["C"][2] == []
    k = spans('class C {\n @get:jvmName("xx") fun m() { aone() }\n}\n', "kotlin")
    assert k["C"][2] == [] and k["m"][2] == ["aone"]


def test_scala3_indentation_blocks():
    from leo_code.core.parser_generic import extract_generic
    src = ("class Account(owner: String):\n  private var bal = initBal()\n\n  def deposit(x: Int): Unit =\n"
           "    bal += x\n    logIt(x)\n\n  def show = render(bal)\nend Account\n\nobject Main:\n"
           "  def main(args: Array[String]): Unit =\n    run()\n\nclass Old {\n  def gg() = gone()\n}\n")
    by = {c.name: (c.start_line, c.end_line, sorted(c.calls), (c.properties or {}).get("class"))
          for c in extract_generic(src, "a", "scala")}
    assert by["Account"] == (1, 9, ["initBal"], None)
    assert by["deposit"] == (4, 6, ["logIt"], "Account") and by["show"][3] == "Account"
    assert by["Main"][:2] == (11, 13) and by["main"] == (12, 13, ["run"], "Main")
    assert by["Old"] == (15, 17, [], None)


def test_scala_and_nested_classes_parse_linearly():
    import time
    from leo_code.core.parser_generic import extract_generic
    cases = [
        ("class A:\n" + "".join(f"  def f{i} = call{i}(1)\n" for i in range(20000)), "scala"),
        ("".join("  " * i + f"class C{i}:\n" + "  " * (i + 1) + "def m = zz(1)\n" for i in range(150)), "scala"),
        ("object A:\n" + "".join(f"  object B{i}:\n    def a = xx(1)\n    def b = yy(2)\n" for i in range(5000)), "scala"),
        ("class A {\n" + "".join(f"  fun f{i}() = call{i}(1)\n" for i in range(20000)) + "}\n", "kotlin"),
    ]
    t = time.perf_counter()
    for src, lang in cases:
        extract_generic(src, "a", lang)
    assert time.perf_counter() - t < 12   # antes: 11 s el primero y 13 s el segundo


def test_generated_one_line_classes_parse_linearly():
    import time
    from leo_code.core.parser_generic import extract_generic
    cases = [("class A { " + " ".join(f"fun f{i}() {{ call{i}() }}" for i in range(8000)) + " }\n", "kotlin"),
             ("class A { " + " ".join(f"def f{i}() = {{ call{i}() }}" for i in range(8000)) + " }\n", "scala"),
             ("object A { " + " ".join(f"def f{i} = call{i}(1)" for i in range(8000)) + " }\n", "scala")]
    t = time.perf_counter()
    for src, lang in cases:
        extract_generic(src, "a", lang)
    assert time.perf_counter() - t < 15   # antes: 30 s, 99 s y >170 s


def test_julia_macro_qualified_where_defs_and_ruby_modifier_defs():
    from leo_code.core.parser_generic import extract_generic
    jl = ("module M\n@inline function fast(x)\n    work(x)\nend\nCSV.resolvesource(p::T) = getsrc(p)\n"
          "f(::Type{T}) where {T} = build(T)\n@noinline g2(x) = h2(x)\nk(x)::Int = kk(x)\nif a(x) == b\n  y(1)\nend\nend\n")
    by = {c.name: sorted(c.calls) for c in extract_generic(jl, "a.jl", "julia") if c.type == "function"}
    assert by == {"fast": ["work"], "resolvesource": ["getsrc"], "f": ["build"], "g2": ["h2"], "k": ["kk"]}
    rb = ("class A\n  private\n  def a1\n    x1()\n  end\n  private def foo(x)\n    bar(x)\n  end\n"
          "  def @h.zz\n    yy()\n  end\nend\n")
    by = {c.name: (c.start_line, sorted(c.calls)) for c in extract_generic(rb, "a.rb", "ruby") if c.type == "function"}
    assert by == {"a1": (3, ["x1"]), "foo": (6, ["bar"]), "zz": (9, ["yy"])}


def test_trailing_lambda_and_method_reference_calls():
    from leo_code.core.parser_generic import extract_generic
    kt = ("class A : B() {\n  fun f(): String {\n    lock.withLock { go() }\n    testIt {\n      xx()\n    }\n"
          "    list.forEach(::onEvent)\n    if (a) { bb() } else { cc() }\n    try { dd() } finally { ee() }\n"
          "    map.set(1, 2)\n    return \"\"\n  }\n}\n")
    by = {c.name: sorted(c.calls) for c in extract_generic(kt, "a.kt", "kotlin")}
    assert by["f"] == ["bb", "cc", "dd", "ee", "forEach", "go", "onEvent", "set", "testIt", "withLock", "xx"]
    sw = ("func f() -> Int {\n  if isEmpty { aa() }\n  if x == nil { nn() }\n  items.map { $0 }\n"
          "  session.request(url).validate {\n  }\n  switch value { default: bb() }\n  self.init(1)\n  return 1\n}\n")
    by = {c.name: sorted(c.calls) for c in extract_generic(sw, "a.swift", "swift")}
    assert by["f"] == ["aa", "bb", "init", "map", "nn", "request", "validate"]
    jv = "class A {\n  void m() {\n    list.forEach(this::onEvent);\n    Foo::new;\n  }\n}\n"
    by = {c.name: sorted(c.calls) for c in extract_generic(jv, "A.java", "java")}
    assert by["m"] == ["forEach", "onEvent"]


def test_brace_call_false_positives_and_long_identifiers():
    import time
    from leo_code.core.parser_generic import extract_generic
    kt = ("class X : Sink by delegate {\n  fun f() {\n    val s = Foo::class.java\n    x?.let { go() }\n"
          "    val a by lazy { mk() }\n  }\n}\n")
    by = {c.name: sorted(c.calls) for c in extract_generic(kt, "a.kt", "kotlin")}
    assert by == {"f": ["go", "lazy", "let", "mk"], "X": []}
    sw = ("func f() {\n  if let value = newValue { aa() }\n  var loading = false { didSet { bb() } }\n"
          "  session\n    .response { r in }\n}\n")
    by = {c.name: sorted(c.calls) for c in extract_generic(sw, "a.swift", "swift")}
    assert by["f"] == ["aa", "bb", "response"]
    t = time.perf_counter()
    for lang in ("kotlin", "swift", "java", "go"):
        extract_generic("fun f() {\n  " + "a" * 100000 + "\n}\n", "a", lang)
    assert time.perf_counter() - t < 2   # `(\w+)\s*\(` volvía a empezar en cada letra: 60 s


def test_elixir_unclosed_sigils_are_linear():
    import time
    from leo_code.core.parser_generic import extract_generic
    src = "defmodule M do\n" + "  x = ~s(a\n" * 20000 + "end\n"
    t = time.perf_counter()
    extract_generic(src, "a.ex", "elixir")
    assert time.perf_counter() - t < 3   # antes: 50 s (cada `~s(` recorría el resto)
    ok = "defmodule M do\n  def ff do\n    x = ~s(a do end)\n    gg(x)\n  end\nend\n"
    by = {c.name: (c.start_line, c.end_line, c.calls) for c in extract_generic(ok, "a.ex", "elixir")}
    assert by["ff"] == (2, 5, ["gg"])
