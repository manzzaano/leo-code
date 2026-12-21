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
