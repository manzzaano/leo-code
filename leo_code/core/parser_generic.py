"""Parser genérico multi-lenguaje vía regex patterns.

Soporta: JavaScript, TypeScript, Go, Rust, Java, Ruby, C, C++, C#, HTML, CSS.
Para lenguajes sin patterns específicos, usa heurística de indentación.
"""

import re
from bisect import bisect_left, bisect_right
from pathlib import Path

from leo_code.core.parser import Capsule, _make_id

# genéricos de Java con dos niveles de anidación: `Map<String, List<Integer>>`, `<T extends Comparable<T>>`
_JG = r"<(?:[^<>\n]|<(?:[^<>\n]|<[^<>\n]*>)*>)*>"
# parámetros, también en varias líneas y con anotaciones `@Named("x")`
_JPARAMS = r"((?:[^()]|\((?:[^()]|\([^()]*\))*\))*?)"   # `cb: (@Sendable (Int) -> Void)?`
# corchetes anidados de Scala: `def f[F[_]: Monad]`
_SG = r"\[(?:[^\[\]\n]|\[(?:[^\[\]\n]|\[[^\[\]\n]*\])*\])*\]"
# nombre de clase que no es palabra de la sintaxis: `foreach (var @interface in xs)`,
# `foreach ($enum as $v)`, `extension on String`
_NOTNAME = r"(?!(?:in|as|on|is|of|type|to|extends|implements|where)\b)"

_LANG_PATTERNS: dict[str, dict[str, str]] = {
    "javascript": {
        "function": r"(?:async\s+)?function\s+(\w+)\s*\((.*?)\)",
        "arrow": r"(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?\((.*?)\)\s*=>",
        "class": r"class\s+(\w+)(?:\s+extends\s+(\w+))?",
        "import": r"import\s+(?:\{[^}]*\}|\*\s+as\s+\w+|\w+)\s+from\s+['\"](.+?)['\"]",
        "require": r"(?:const|let|var)\s+\w+\s*=\s*require\(['\"](.+?)['\"]\)",
    },
    "typescript": {
        "function": r"(?:async\s+)?function\s+(\w+)\s*\((.*?)\)(?:\s*:\s*\w+)?",
        "arrow": r"(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?\((.*?)\)\s*=>",
        "class": r"class\s+(\w+)(?:\s+extends\s+(\w+))?(?:\s+implements\s+[^{]+)?",
        "interface": r"(?:export\s+)?interface\s+(\w+)",
        "type": r"(?:export\s+)?type\s+(\w+)\s*=",
        "import": r"import\s+(?:\{[^}]*\}|\*\s+as\s+\w+|\w+)\s+from\s+['\"](.+?)['\"]",
    },
    "go": {
        # genéricos (`func Map[T any]`, `(s *Stack[T])`) y receptor: el tipo del receptor
        # va como clase del método (`Server.Run` y la función `Run` no son el mismo)
        "function": r"func\s+(?:\(\s*(?:\w+\s+)?\*?\s*(\w+)(?:\[[^\]]*\])?\s*\)\s*)?(\w+)\s*(?:\[[^\]]*\])?\s*\((.*?)\)",
        "struct": r"type\s+(\w+)(?:\[[^\]]*\])?\s+struct\s*\{",
        "interface": r"type\s+(\w+)(?:\[[^\]]*\])?\s+interface\s*\{",
        "import_block": r'import\s+(?:\w+\s+)?["]([^"]+)["]',
    },
    "rust": {
        "function": r"(?:pub(?:\s*\(\s*crate\s*\))?\s+)?fn\s+(\w+)\s*[<(](.*?)[)>]",
        "struct": r"(?:pub\s+)?struct\s+(\w+)(?:<[^>]+>)?",
        "enum": r"(?:pub\s+)?enum\s+(\w+)",
        # `impl fmt::Display for Foo` es de Foo (antes se llamaba `fmt`)
        # al principio de línea: `x: impl Into<T>` en un parámetro no es un bloque impl
        "impl": (r"^[ \t]*(?:(?:unsafe|default)\s+)*impl\s*(?:<[^{]*?>)?\s+(?:[\w:]+(?:<[^{]*?>)?\s+for\s+)?"
                 r"(?:&\s*(?:'\w+\s+)?(?:mut\s+)?|dyn\s+)?(?:[\w]+::)*(\w+|\[[^\]\n]*\]|\([^)\n]*\))"),
        "mod": r"(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+(\w+)\s*\{",
        "trait": r"(?:pub\s+)?trait\s+(\w+)",
        "use": r"use\s+(.+?);",
    },
    "java": {
        "method": (r"(?:public|private|protected)\s+(?:(?:static|final|abstract|synchronized|native|default)\s+)*+"
                   r"(?:" + _JG + r"\s+)?(?:[\w.]+(?:" + _JG + r")?(?:\[\])*\s+)?(\w+)\s*\(" + _JPARAMS + r"\)"),
        # sin modificador de acceso (paquete): `void bar() {`, `static <T> List<T> of(…)`,
        # `@Override String toString() {`; parámetros en varias líneas
        "pkg_method": (r"^[ \t]*(?:@[\w.]+(?:\([^)\n]*\))?[ \t]+)*"
                       r"(?:(?:static|final|abstract|synchronized|native|default)\s+)*+"
                       r"(?:" + _JG + r"\s+)?(?!(?:return|new|else|throw|case|yield|package|import|record|class|interface|enum)\b)"
                       r"[A-Za-z_][\w.]*(?:" + _JG + r")?(?:\[\])*[ \t]+(\w+)\s*\(" + _JPARAMS + r"\)"
                       r"(?!\s*default\b)(?=[^;{=]*\{)"),
        "class": r"(?:public\s+)?(?:abstract\s+)?class\s+(\w+)",
        "interface": r"(?:public\s+)?interface\s+(\w+)",
        "enum": r"(?:public\s+)?enum\s+(\w+)",
        "record": r"(?:public\s+)?record\s+(\w+)\s*\(",
        "import": r"import\s+(.+?);",
    },
    "ruby": {
        # `def self.x` / `def Foo.x`, `x?`, `x!`, `x=`: antes el grupo 1 era `self.` (o None)
        # y casi todos los métodos se perdían (sinatra: 82 de 896)
        # `private def x` / `memoize def x` / `def @h.x` también (rack perdía sus llamadas)
        "def": (r"^[ \t]*(?:(?:private|protected|public|private_class_method|module_function|memoize|"
                r"memo_wise|override|sig|abstract)[ \t]+)?def\s+(?:@?\w+\.)?(\w+[?!=]?)(?![.\w])(?:\s*\((.*?)\))?"),
        # operadores: def ==(o), def [](k), def <=>(o), def -@
        "op_def": (r"^[ \t]*def\s+(?:\w+\.)?(===?|!=|<=>|=~|!~|\[\]=?|[-+!~]@|<<|>>|<=|>=|\*\*"
                   r"|[-+*/%<>!~^&|])\s*(?:\((.*?)\))?"),
        "class": r"^[ \t]*class\s+(?:\w+::)*([A-Z]\w*)(?:\s*<\s*([\w:]+))?",
        "module": r"^[ \t]*module\s+(?:\w+::)*([A-Z]\w*)",
        "require": r"require\s+['\"](.+?)['\"]",
    },
    "c": {
        "function": r"(?:static\s+)?(?:inline\s+)?\w+(?:\s*\*)?\s+(\w+)\s*\((.*?)\)",
    },
    "cpp": {
        "function": r"(?:virtual\s+)?(?:static\s+)?\w+(?:::\w+)?(?:\s*[*&])?\s+(\w+)\s*\((.*?)\)",
        "class": r"class\s+(\w+)(?:\s*:\s*public\s+\w+)?",
        "include": r'#include\s+[<"](.+?)[>"]',
    },
    "csharp": {
        # al inicio de línea: sin `^`, cada `public` de una línea larga reintentaba el resto
        # (`public ` x 20.000: 5 s)
        "method": (r"^[ \t]*(?:\[[^\]\n]*\][ \t]*)*(?:(?:public|private|protected|internal|static|async|override|virtual|abstract|sealed"
                   r"|readonly|partial|extern|new|unsafe)\s+)++"
                   r"(?!(?:class|struct|interface|record|enum|delegate|event|namespace)\b)"
                   r"[\w.]+(?:" + _JG + r")?(?:\[[,\s]*\])*\??\s+(\w+)\s*(?:" + _JG + r")?\s*\(" + _JPARAMS + r"\)"),
        # sin modificador (privado por defecto): `void Foo() {` / `int X() => 1;`
        "pkg_method": (r"^[ \t]*(?:\[[^\]\n]*\][ \t]*)*"
                       r"(?!(?:return|new|else|throw|case|yield|await|using|var|class|struct|interface|record"
                       r"|enum|namespace|delegate|event)\b)"
                       r"[A-Za-z_][\w.]*(?:" + _JG + r")?(?:\[[,\s]*\])*\??[ \t]+(\w+)\s*(?:" + _JG + r")?\s*\("
                       + _JPARAMS + r"\)(?=\s*(?:where\b[^{;]*)?(?:\{|=>))"),
        "class": (r"(?<![@\w])(?:class|struct|interface|enum|record(?:[ \t]+(?:class|struct))?)[ \t]+"
                  + _NOTNAME + r"(\w+)"),
        "using": r"using\s+([^;]+);",
    },
    "php": {
        "function": r"function\s+&?(\w+)\s*\(" + _JPARAMS + r"\)",
        # `new class(...)` / `new class extends X` es anónima; `Foo::class` no lleva espacio
        "class": r"(?<!new )(?<![$\w])(?:class|trait|interface|enum)[ \t]+" + _NOTNAME + r"(\w+)",
        "import": r"(?:require(?:_once)?|include(?:_once)?|use)\s+['\x22](.+?)['\x22]",
    },
    "swift": {
        "function": r"func\s+(\w+)\s*(?:" + _JG + r")?\s*\(" + _JPARAMS + r"\)",
        # `class func f(` / `class var x` son miembros de tipo, no una clase
        "class": (r"\b(?:class|actor|protocol|enum)[ \t]+" + _NOTNAME
                  + r"(?!(?:func|var|let|subscript|init|override|final|static)\b)(\w+)"),
        "struct": r"struct\s+(\w+)(?:\s*:\s*\w+)?",
        # `extension Foo` agrupa métodos de Foo: dueño para `Foo.bar`
        "extension": r"^[ \t]*(?:(?:public|internal|private|fileprivate)[ \t]+)?extension[ \t]+(?:\w+\.)*(\w+)",
        "import": r"import\s+(\w+)",
    },
    "kotlin": {
        # `fun <T> f(`, `fun String.ext(`, `fun List<X>.f(`; parámetros en varias líneas
        "function": (r"\bfun\s+(?:" + _JG + r"\s*)?(?:[\w.]+(?:" + _JG + r")?\??\.)?(\w+|`[^`\n]+`)\s*\("
                     + _JPARAMS + r"\)"),
        "class": r"\b(?:class|interface|object)[ \t]+" + _NOTNAME + r"(\w+)",
        "import": r"import\s+([\w.]+)",
    },
    "scala": {
        # también sin paréntesis: `def size = {`, `def name: String = …`, `override def
        # toString = …` (antes no eran cápsulas y su cuerpo iba a la clase)
        # operadores (`def +(x)`, `def ==(o)`) y nombres entre backticks (`def \`type\``)
        "function": r"\bdef\s+(\w+_[!#%&*+\-/<=>?@\\^|~:]+|\w+|`[^`\n]+`|[!#%&*+\-/<=>?@\\^|~:]+)\s*(?:" + _SG + r")?\s*(?:\(" + _JPARAMS + r"\)|(?=[:=]|\{|\n))",
        "class": r"\b(?:class|trait)[ \t]+" + _NOTNAME + r"(\w+)",
        "object": r"object\s+(\w+)",
        "import": r"import\s+([\w.]+)",
    },
    "dart": {
        # cualquier tipo de retorno (`List<int> f(`, `Future<void> g() async`), getters y
        # constructores con nombre; solo con cuerpo (`{` o `=>`): una llamada acaba en `;`
        "function": (r"^[ \t]*(?:@\w+(?:\([^)\n]*\))?[ \t]+)*(?:(?:static|external|factory|abstract)\s+)*"
                     r"(?:(?!(?:return|new|else|throw|await|yield|if|for|while|switch|catch|assert|case)\b)"
                     # tipo función de retorno: `int Function(int) f(`, `void Function()? g(`
                     r"[\w.$]+(?:" + _JG + r")?\??(?:[ \t]+Function[ \t]*(?:" + _JG + r")?\([^()\n]*\)\??)?[ \t]+)?(?:set[ \t]+)?(\w+(?:\.\w+)?)\s*(?:" + _JG + r")?\s*\("
                     + _JPARAMS + r"\)\s*(?:async\*?|sync\*)?\s*(?:\{|=>)"),
        # `abstract mixin class X`, `extension type Foo._(…)`; `extension on String` no tiene nombre
        "class": (r"\b(?:(?:mixin[ \t]+)?class|mixin|enum|extension(?:[ \t]+type)?)[ \t]+"
                  + _NOTNAME + r"(?!class\b)(\w+)"),
        "getter": (r"^[ \t]*(?:@\w+[ \t]+)*(?:(?:static|external)[ \t]+)?(?:[\w.$]+(?:" + _JG
                   + r")?\??[ \t]+)?get[ \t]+(\w+)\s*(?:async\s*)?(?:\{|=>)"),
        "import": r"import\s+['\x22](.+?)['\x22]",
    },
    "lua": {
        # `function M.f(` / `function obj:m(` (la API de casi todo módulo) y `M.f = function(`
        "function": r"^[ \t]*(?:local\s+)?function\s+([\w.:]+)\s*\((.*?)\)",
        "assign": r"^[ \t]*(?:local\s+)?([\w.:]+)\s*=\s*function\s*\((.*?)\)",
        "require": r"require\s*\(?\s*['\x22](.+?)['\x22]",
    },
    "r": {
        "function": r"(\w+)\s*<-\s*function\s*\((.*?)\)",
        "import": r"library\((\w+)\)|source\(['\x22](.+?)['\x22]\)",
    },
    "elixir": {
        "function": (r"^[ \t]*(?:def|defp|defmacro|defmacrop|defguard|defguardp|defdelegate)"
                     r"\s+(\w+[?!]?)(?:\s*\((.*?)\))?"),
        "module": r"^[ \t]*defmodule\s+([\w.]+)",
        "import": r"(?:import|alias|require)\s+([\w.]+)",
    },
    "haskell": {
        "type_sig": r"(\w+)\s*::",
        "import": r"import\s+(?:qualified\s+)?([\w.]+)",
    },
    "perl": {
        "function": r"sub\s+(\w+)\s*\{",
        "package": r"package\s+(\w+)",
        "import": r"use\s+([\w:]+)",
    },
    "julia": {
        # la lista de parámetros puede seguir en otra línea (`function f(a,\n b)`)
        # con macros delante (`@inline function f(`), nombre calificado (`CSV.f(x) = …`),
        # `where {T}` y tipo de retorno (`f(x)::Int = …`): CSV.jl perdía ~250 defs
        "function": r"^[ \t]*(?:@\w+\s+)*function\s+([\w.]+!?)\s*(?:\{[^}\n]*\})?\s*\(([^)\n]*)",
        "short": (r"^[ \t]*(?:@\w+\s+)*([\w.]*\w!?)\s*(?:\{[^}\n]*\})?\s*\(([^()\n]*(?:\([^()\n]*\)[^()\n]*)*)\)"
                  r"(?:\s*::\s*[\w.{}]+)?(?:\s*where\s*(?:\{[^}\n]*\}|[\w<:.]+))?\s*=(?![=>])"),   # f(x) = x + 1
        "macro": r"^[ \t]*macro\s+(\w+)\s*\((.*?)\)",
        "struct": r"^[ \t]*(?:mutable\s+)?struct\s+(\w+)",
        "module": r"^[ \t]*(?:bare)?module\s+(\w+)",
        "import": r"(?:import|using)\s+([\w.]+)",
    },
    "objectivec": {
        "method": r"[-+]\s*\([^)]*\)\s*(\w+)",
        "class": r"@interface\s+(\w+)",
        "import": r'#import\s+[<"](.+?)[>"]',
    },
    "shell": {
        # `f() {`, `function f {` y `function f() {`
        "function": r"^[ \t]*(?:function\s+([\w:-]+)\s*(?:\(\s*\))?|([\w:-]+)\s*\(\s*\))\s*\{",
        "import": r"(?:source|\.)\s+['\x22]?(.+?)['\x22]?$",
    },
    "sql": {
        # sin distinguir mayúsculas y con esquema (`public.foo`: antes se llamaba `public`)
        "function": (r"(?i)CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\s+"
                     r"(?:[\w\x22]+\.)?\x22?(\w+)\x22?\s*\((.*?)\)"),
        "table": r"(?i)CREATE\s+(?:(?:GLOBAL\s+|LOCAL\s+)?TEMP(?:ORARY)?\s+|UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:[\w\x22]+\.)?\x22?(\w+)",
        "view": r"(?i)CREATE\s+(?:OR\s+REPLACE\s+)?(?:MATERIALIZED\s+)?VIEW\s+(?:[\w\x22]+\.)?\x22?(\w+)",
    },
}

_LANG_COMMENT: dict[str, str] = {
    "javascript": "//", "typescript": "//", "go": "//", "rust": "//",
    "java": "//", "c": "//", "cpp": "//", "csharp": "//",
    "php": "//", "swift": "//", "kotlin": "//", "scala": "//",
    "dart": "//", "objectivec": "//", "julia": "#", "ruby": "#",
    "perl": "#", "r": "#", "shell": "#", "sql": "--",
    "haskell": "--", "elixir": "#", "lua": "--",
}

_FUNC_DECORATION = r"^\s*(?:pub|export|static|async|virtual|inline|const|fn|func|def|function|class)\b"


def extract_generic(content: str, file_path: str, language: str) -> list[Capsule]:
    patterns = _LANG_PATTERNS.get(language)
    if patterns is None:
        return _extract_heuristic(content, file_path, language)

    module_name = Path(file_path).stem
    capsules = []
    # una definición por línea y clase de símbolo: `class A { void M() {} }` o
    # `interface I { fun x() }` perdían la clase (o el método) por compartir línea
    seen_lines: set[tuple] = set()
    lines = content.split("\n")
    # Lenguajes de llaves: los símbolos, el fin del cuerpo y las llamadas se buscan con
    # strings y comentarios tapados (mismas posiciones). Antes un `"func Bogus() {"` era una
    # función y una `{` en un string descuadraba el cuerpo.
    masked = _mask(content, language) if language in _MASKED_LANGS else None
    pairs = _brace_pairs(masked) if masked is not None and language in _BRACE_LANGS else None
    mlines = masked.split("\n") if masked is not None and language in _KW_LANGS | {"sql"} else None
    if mlines is not None and language != "sql":
        from leo_code.core.parser_keyword import block_ends
        kw_index = block_ends(mlines, language)   # una pasada por archivo
    elif language == "scala" and masked is not None:
        kw_index = _indent_index(masked.split("\n"))   # Scala 3: una pasada por archivo
    else:
        kw_index = None
    # línea de un offset por bisección: contar "\n" desde el principio en cada símbolo era
    # cuadrático en archivos con miles de funciones
    newlines = [m.start() for m in re.finditer("\n", content)]

    for ptype, pattern in patterns.items():
        src = content if (masked is None or ptype in _IMPORT_TYPES) else masked
        for match in re.finditer(pattern, src, re.MULTILINE):
            lineno = bisect_right(newlines, match.start() - 1) + 1

            # con el nombre: `void m() { new Runnable(){ public void run(){…} }; }` perdía `m`
            # (otro patrón ya había cogido `run` en esa línea)
            key = (lineno, ptype in _CLASS_PTYPES, _match_name(match))
            if key in seen_lines and ptype not in ("import", "require", "include", "using"):
                continue

            if _is_comment(lines, lineno, language):
                continue

            seen_lines.add(key)
            cap = _build_capsule(match, ptype, language, file_path, module_name, content, lineno, lines,
                                 masked, pairs, newlines, mlines, kw_index)
            if cap:
                capsules.append(cap)

    attach_owner_classes(capsules)
    _own_class_calls(capsules, lines, language, masked, pairs, newlines)
    if language not in ("ruby", "elixir"):   # ahí `def run` no lleva paréntesis: no se distingue
        _drop_nested_headers(capsules, masked if masked is not None else content, newlines)
    return capsules


def _drop_nested_headers(caps: list[Capsule], text: str, newlines: list[int]) -> None:
    """La cabecera de un método anidado (clase anónima, función local) no es una llamada
    del que lo contiene: `void f() { new Runnable() { public void run() {…} }; }` daba a f
    una llamada a `run` (gson ~170, okhttp ~560). Se quita si el nombre no aparece seguido
    de `(`, `[` o `<` más veces que defs con ese nombre hay dentro. Las llamadas del anidado
    se quedan también en el de fuera: impact las necesita."""
    defs = sorted((c.start_line, c.end_line, c.name) for c in caps if c.type == "function")
    if len(defs) < 2:
        return
    def_starts = [d[0] for d in defs]
    starts = [0] + [n + 1 for n in newlines]
    off = lambda ln: starts[ln - 1] if ln - 1 < len(starts) else len(text)
    use = re.compile(r"(?<![\w$])(\w+)\s*[(\[<]")
    for f in caps:
        if f.type != "function" or not f.calls or f.end_line == f.start_line:
            continue   # de una línea: lo de esa línea no se sabe si está dentro
        # anidadas: empiezan en una línea posterior (las de la misma línea, no: miles de
        # miembros en una línea generada eran cuadráticos)
        lo, hi = bisect_right(def_starts, f.start_line), bisect_right(def_starts, f.end_line)
        if lo == hi:
            continue
        own = set(f.calls)
        inner: dict[str, int] = {}
        for _a, b, name in defs[lo:hi]:
            if b <= f.end_line and name in own:
                inner[name] = inner.get(name, 0) + 1
        if not inner:
            continue
        seen: dict[str, int] = {}
        for m in use.finditer(text, off(f.start_line), off(f.end_line + 1)):
            if m.group(1) in inner:
                seen[m.group(1)] = seen.get(m.group(1), 0) + 1
        drop = {name for name, n in inner.items() if seen.get(name, 0) <= n}
        if drop:
            f.calls = [c for c in f.calls if c not in drop]


def _match_name(match: re.Match) -> str:
    return next((g for g in match.groups() if g), match.group(0)).strip("`")


def _find_word(text: str, word: str, start: int, end: int) -> int | None:
    """Posición absoluta de `word` en `text[start:end]` sin letras, dígitos, `_` ni `$`
    pegados. Sin compilar una regex por nombre (con miles de miembros era la mitad del
    tiempo) ni copiar la línea (8000 miembros en una línea: cuadrático)."""
    if not word:
        return None
    i = text.find(word, start, end)
    while i >= 0:
        before = text[i - 1] if i > start else " "
        j = i + len(word)
        after = text[j] if j < end else " "
        if not (before.isalnum() or before in "_$") and not (after.isalnum() or after in "_$"):
            return i
        i = text.find(word, i + 1, end)
    return None


def _own_class_calls(caps: list[Capsule], lines: list[str], language: str, masked: str | None,
                     pairs: dict[int, int] | None, newlines: list[int]) -> None:
    """Llamadas de una clase = las de su cuerpo fuera de sus funciones y de sus clases
    anidadas (inicializadores, bloques estáticos, DSL de Ruby). Antes la clase sumaba las de
    todos sus métodos y salía en who_calls como llamadora de todo lo que llaman (gson: 1 de
    cada 4 callers; rack: 58 %), e impact subía por quien la construye. Como Go, donde el
    struct nunca tuvo cuerpo con métodos.

    Lenguajes de llaves: se tapa de cada miembro solo del nombre a su `}` (en `void m() {}
    int y = g();` la `g` sigue siendo de la clase). Resto: líneas enteras."""
    text = masked if masked is not None else "\n".join(lines)
    starts = [0] + [n + 1 for n in newlines]
    off = lambda ln: starts[ln - 1] if ln - 1 < len(starts) else len(text)
    members = sorted((c for c in caps if c.type == "function" or c.type == "class"),
                     key=lambda c: (c.start_line, -c.end_line))
    member_starts = [m.start_line for m in members]
    spans: dict[str, tuple[int, int]] = {}

    def span_of(m: Capsule) -> tuple[int, int]:
        if m.id in spans:
            return spans[m.id]
        span = None
        if pairs is not None:
            a = off(m.start_line)
            hit = _find_word(text, m.name.strip("`"), a, off(m.start_line + 1))
            if hit is not None:
                hit -= a
                o = text.find("{", a + hit, off(m.end_line + 1))
                if o >= 0 and pairs.get(o, o) < off(m.end_line + 1):
                    end = pairs.get(o, o) + 1
                    if end < off(m.end_line):   # `= try {…}\n finally {…}`: hasta su última línea
                        end = off(m.end_line + 1)
                    # desde el principio de la línea si antes del nombre solo hay la
                    # cabecera (`int Function(int) f(`: `Function(` no es una llamada de la clase)
                    head = "" if hit > 300 else re.sub(r"\bFunction\s*(?:<[^>\n]*>)?\s*\([^()\n]*\)|@[\w.:]+(?:\s*\([^()\n]*\))?",
                                  "", text[a:a + hit])   # y las anotaciones
                    # `val x = reg(object : R { fun m() {…} })`: la cabecera tiene `=`/`(`,
                    # y `reg(` sí es de la clase
                    # (una cabecera de más de 300 caracteres no es solo cabecera: línea generada)
                    span = (a if hit <= 300 and not re.search(r"[;{}(=]", head) else a + hit, end)
        if span is None:   # sin llaves o sin cuerpo: sus líneas enteras
            span = (off(m.start_line), off(m.end_line + 1))
        spans[m.id] = span
        return span

    for k in (c for c in caps if c.type == "class" and c.end_line > c.start_line):
        # miembros por bisección y solo los de fuera: lo de un miembro anidado ya lo tapa el
        # que lo contiene (antes, carácter a carácter y todos: cúbico con clases anidadas)
        i0 = bisect_left(member_starts, k.start_line)
        i1 = bisect_right(member_starts, k.end_line)
        lo, hi = off(k.start_line), off(k.end_line + 1)
        cut: list[tuple[int, int]] = []
        for m in members[i0:i1]:
            if m is k or m.end_line > k.end_line or (m.type != "function" and m.start_line == k.start_line):
                continue
            x, y = span_of(m)
            x, y = max(x, lo), min(y, hi)
            if y <= x:
                continue
            if cut and x <= cut[-1][1]:
                if y > cut[-1][1]:
                    cut[-1] = (cut[-1][0], y)
                continue
            cut.append((x, y))
        if not cut:
            continue
        parts, pos = [], lo
        for x, y in sorted(cut):
            if x > pos:
                parts.append(text[pos:x])
            parts.append(re.sub(r"[^\n]+", " ", text[max(x, pos):y]))
            pos = max(pos, y)
        parts.append(text[pos:hi])
        own = "".join(parts)
        if language in _KW_LANGS:
            from leo_code.core.parser_keyword import strip_headers
            own = strip_headers(own, language)
        # sin su propio nombre: `class A(x: Int)` (Kotlin, Scala) no es una llamada a A
        k.calls = [c for c in _find_calls_in_block(own, language) if c != k.name]


_OWNER_TYPES = {"class"}
_CLASS_PTYPES = {"class", "struct", "interface", "enum", "impl", "trait", "module", "type", "mod",
                 "record", "table", "view", "extension", "object"}


_RUST_MOD = re.compile(r"[ \t]*(?:pub(?:\([^)]*\))?\s+)?mod\s")


def _indent(c: Capsule) -> int:
    first = (c.content or "").split("\n", 1)[0]
    return len(first) - len(first.lstrip(" \t"))
_METHOD_TYPES = {"function", "method"}


def attach_owner_classes(caps: list[Capsule]) -> None:
    """Pone `properties["class"]` a cada función cuyo contenedor más interno es una clase
    (`Foo.bar` en get_context para TS, Java, Rust, Ruby…; Python y Go ya lo traen). Una
    función anidada en otra no es método. Orden por inicio: una pasada con pila."""
    spans = sorted((c for c in caps if c.type in _OWNER_TYPES | _METHOD_TYPES
                    and c.end_line >= c.start_line),
                   # en la misma línea, clase y luego método antes que una función interna
                   key=lambda c: (c.start_line, -c.end_line, c.type not in _OWNER_TYPES,
                                  c.type != "method"))
    # un método es miembro directo de su clase: un nivel de sangría más. Más hondo cuelga de
    # algo que no es cápsula (clase anónima `new X() {`, `object`, `struct` interno) o de una
    # clase cuyo rango aproximado acabó antes (Ruby): mejor sin clase que con la de fuera
    step = min((_indent(c) for c in spans if _indent(c) > 0), default=0)
    stack: list[Capsule] = []
    for c in spans:
        while stack and stack[-1].end_line < c.start_line:
            stack.pop()
        while stack and stack[-1].end_line < c.end_line:   # rangos aproximados que se cruzan
            stack.pop()
        if (c.type in _METHOD_TYPES and stack and stack[-1].type in _OWNER_TYPES
                and not _RUST_MOD.match(stack[-1].content or "")             # Rust `mod tests`
                and (not step or _indent(c) == _indent(stack[-1]) + step
                     or c.start_line == stack[-1].start_line)):   # `class A { void M() {} }`
            props = c.properties if c.properties is not None else {}
            if not props.get("class") and "." not in c.name and stack[-1].name != c.name:
                props["class"] = stack[-1].name
                c.properties = props
        stack.append(c)


_IMPORT_TYPES = {"import", "require", "include", "using", "use", "import_block"}
_BRACE_LANGS = {"javascript", "typescript", "go", "rust", "java", "c", "cpp", "csharp",
                "php", "swift", "kotlin", "scala", "dart", "objectivec", "shell"}
_KW_LANGS = {"ruby", "lua", "elixir", "julia"}   # bloques que cierran con `end`
_MASKED_LANGS = _BRACE_LANGS | _KW_LANGS | {"sql"}
# `fn new` / `fn default` son nombres válidos en Rust, Go, Swift o Kotlin (con su palabra
# clave delante); en el resto, `new Foo(` o `case x(` los cazaba el patrón suelto
_KEYWORD_DEF = {"rust", "go", "swift", "kotlin", "scala", "php", "elixir", "julia", "lua"}


def _mask(content: str, language: str) -> str:
    """`content` con strings, comentarios y literales de carácter en espacios (los saltos de
    línea se quedan): las posiciones y las líneas no cambian."""
    from leo_code.core.parser_keyword import mask_parts
    own = mask_parts(language)
    if own is not None:
        # relleno \x01, no espacios: `x += 'a' if c` tapado con espacios parecía `x = if c`
        # (un if que abre bloque); \x01 no es \s ni \w
        rx = re.compile("|".join(f"(?:{p})" for p in own), re.MULTILINE)
        return rx.sub(lambda m: re.sub(r"[^\n]", "\x01", m.group(0)), content)
    # `|\Z`: un `/*` sin cerrar llega al final de una vez (sin, cada `/*` recorría el resto)
    parts = [r"/\*[\s\S]*?(?:\*/|\Z)"]
    if language == "rust":   # los comentarios de bloque se anidan: /* a /* b */ fn x() {} */
        # (dos niveles; alternativas sin ambigüedad y el interior sin cerrar llega al final:
        # lineal, un `/*` suelto con muchos `/*` dentro no recorre el archivo por cada uno)
        parts = [r"/\*(?:[^/*]|/(?!\*)|\*(?!/)|/\*(?:[^*]|\*(?!/))*(?:\*/|\Z))*(?:\*/|\Z)"]
    if language in ("java", "kotlin", "scala", "swift", "dart"):
        parts.append(r'"""[\s\S]*?(?:"""|\Z)')
    # sin cerrar llegan al final (`|\Z`): si no, cada apertura recorría el resto del archivo.
    # Grupos con nombre: en el patrón unido, un `\1` apuntaría al grupo de otra alternativa
    if language == "rust":
        parts.append(r'\bb?r(?P<rh>#*)"[\s\S]*?(?:"(?P=rh)|\Z)')          # r#"…"#, br"…"
    if language == "swift":
        parts.append(r'(?P<sw>#+)"[\s\S]*?(?:"(?P=sw)|\Z)')               # #"…"#, #"""…"""#
    if language == "csharp":
        parts.append(r'\$*(?P<cr>"{3,})[\s\S]*?(?:(?P=cr)|\Z)')         # raw """…""" (C# 11)
        parts.append(r'\$?@\$?"(?:[^"]|"")*"')                     # @"C:\dir\" con "" dentro
    # interpolación con strings dentro: "a ${if (b) "}" else "c"} d" (Kotlin, Dart, Scala) o
    # "a \(d["}"]) b" (Swift); el `"` interior cerraba el string y la `}` descuadraba el cuerpo
    # Un nivel de llaves o paréntesis dentro, con sus strings (`${m.map { "}" }}`). Sin cerrar,
    # el string acaba en su línea: si no, cada `"` de una línea larga la recorría entera
    _str = r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\''
    # la interpolación puede cruzar líneas (`"${f(\n a,\n)}"`, okhttp HttpUrl.parse); con tope
    # de piezas para que una `${` sin cerrar no recorra el archivo desde cada `"`
    _inner = (r'(?:[^{}()"\']|' + _str + r'|\{(?:[^{}"\']|' + _str + r'){0,2000}\}'
              r'|\((?:[^()"\']|' + _str + r'){0,2000}\)){0,2000}')
    _eol = r'(?:"|\\?(?=\n|\Z))'   # también con una `\` suelta al final de la línea
    if language in ("kotlin", "dart", "scala"):
        parts.append(r'"(?:\\.|\$\{' + _inner + r'\}|[^"\\\n])*' + _eol)
        if language == "dart":
            parts.append(r"'(?:\\.|\$\{" + _inner + r"\}|[^'\\\n])*(?:'|\\?(?=\n|\Z))")
    if language == "swift":
        parts.append(r'"(?:\\\(' + _inner + r'\)|\\.|[^"\\\n])*' + _eol)
    if language in ("c", "cpp", "objectivec"):
        parts.append(r'\b(?:u8|[uUL])?R"(?P<rd>[^(\s"]*)\([\s\S]*?(?:\)(?P=rd)"|\Z)')   # R"(…)"
    if language == "php":
        parts.append(r"<<<[ \t]*['\"]?(?P<hd>\w+)['\"]?\r?\n[\s\S]*?(?:\n[ \t]*(?P=hd)\b|\Z)")  # heredoc
        parts.append(r"#(?!\[)[^\n]*")                               # comentario # (no #[Attr])
    parts.append(r'"(?:\\.|[^"\\\n])*"')
    if language in ("go", "javascript", "typescript", "dart"):
        parts.append(r"`[^`]*`")
    if language == "php":
        # en PHP las dos comillas cruzan líneas; la doble primero: `"/ … \'[^\']*\' …/x"` (laravel)
        # dejaba un `'` suelto que, ya multilínea, se tragaba el método siguiente
        parts.insert(len(parts) - 1, r'"(?:\\.|[^"\\])*"')
        parts.append(r"'(?:\\.|[^'\\])*'")
    elif language in ("dart", "javascript", "typescript"):
        parts.append(r"'(?:\\.|[^'\\\n])*'")   # strings con comilla simple
    else:
        # carácter: 'a', '\n', '{' (no los lifetimes de Rust `'a`)
        parts.append(r"'(?:\\.|[^'\\\n])'")
    # el `//` va después de los strings: `"http://x"` es un string, no un comentario
    parts.append(r"//[^\n]*")
    rx = re.compile("|".join(f"(?:{p})" for p in parts))
    return rx.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), content)


def _build_capsule(match: re.Match, ptype: str, language: str,
                   file_path: str, module_name: str, content: str,
                   lineno: int, lines: list[str], masked: str | None = None,
                   pairs: dict[int, int] | None = None,
                   newlines: list[int] | None = None,
                   mlines: list[str] | None = None, kw_index=None) -> Capsule | None:
    groups = match.groups()
    owner = None
    if language == "go" and ptype == "function":
        owner, groups = groups[0], groups[1:]
    if language == "shell" and ptype == "function":   # `function f {` o `f() {`
        groups = (groups[0] or groups[1],)
    name = groups[0] if groups else ""
    if not name:
        return None
    if language == "elixir":
        name = name.rstrip(".")   # `alias A.B.{X, Y}`
    if language in ("lua", "elixir", "julia") and ptype not in _IMPORT_TYPES and re.search(r"[.:]\w", name):
        # `function M.f` / `obj:m` / `defmodule A.B` / `function Base.show`: nombre y dueño
        head, name = re.split(r"[.:](?=[^.:]*$)", name, maxsplit=1)
        if ptype != "module":
            owner = re.split(r"[.:]", head)[-1]
    if language in ("kotlin", "scala") and name.startswith("`"):
        name = name.strip("`")   # fun `returns 200 when ok`()
    reserved = {"if", "for", "while", "switch", "return", "throw", "else", "catch"}
    if language not in _KEYWORD_DEF:
        reserved |= {"new", "case", "default"}
    # tras `function`/`fun`/`func` el nombre puede ser cualquiera (PHP `public function catch(`)
    keyword_named = language in ("php", "kotlin", "swift", "scala") and ptype == "function"
    if name in reserved and not keyword_named:
        return None

    params = (groups[1] if len(groups) > 1 else "") or ""   # grupo opcional: None
    if "\n" in params:   # parámetros en varias líneas: la firma en una
        params = re.sub(r"\s+", " ", params).strip()

    type_map = {
        "function": "function", "arrow": "function", "method": "function", "def": "function",
        "pkg_method": "function",
        "class": "class", "struct": "class", "interface": "class",
        "enum": "class", "impl": "class", "trait": "class", "module": "class", "type": "class",
        "mod": "class", "record": "class", "table": "class", "view": "class",
        "extension": "class", "getter": "function", "object": "class",
        "import": "module", "require": "module", "use": "module",
        "import_block": "module", "include": "module", "using": "module",
    }
    ctype = type_map.get(ptype, "function")

    sig = _build_signature(language, ptype, name, params)

    if mlines is not None and language != "sql" and ptype not in _IMPORT_TYPES:
        from leo_code.core.parser_keyword import block_end
        end_lineno = block_end(kw_index, mlines, lineno, language)
        # sin la propia definición (antes contaba como llamada a sí misma)
        from leo_code.core.parser_keyword import strip_headers
        # sin cabeceras de definición: `def plain(x)` dentro de una clase no es una llamada
        body = strip_headers("\n".join(mlines[lineno - 1:end_lineno]), language)
        calls = [c for c in _find_calls_in_block(body, language) if c != name]
    elif language == "sql" and masked is not None and ptype not in _IMPORT_TYPES:
        from leo_code.core.parser_keyword import sql_end
        end_lineno = sql_end(masked, match.start(), newlines or [], lineno)
        # líneas partidas una vez por archivo (antes masked.split en cada sentencia: cuadrático)
        calls = _find_calls_in_block("\n".join((mlines or [])[lineno - 1:end_lineno]), language)
    elif masked is not None and ptype not in _IMPORT_TYPES:
        # `type X struct {`: el patrón ya se comió la `{` que abre el cuerpo
        text = match.group(0)
        begin = match.start() + text.rfind("{") if text.rstrip().endswith("{") else match.end()
        expr_eq = language in _EXPR_EQ
        no_semi = language in _NO_SEMI
        end_pos = _brace_end(masked, begin, pairs or {}, expr_eq, no_semi)
        end_lineno = (bisect_right(newlines or [], end_pos - 1) + 1) if end_pos is not None else lineno
        # llamadas tras la cabecera (antes la propia definición contaba como llamada a sí
        # misma); un cuerpo sin cerrar llega al final: se mira como mucho 100 KB
        if end_pos is None:   # sin llaves: las llamadas de la expresión hasta su `;`
            stop = -_body_open(masked, begin, expr_eq, no_semi) - 1
            # firma en varias líneas sin cuerpo (`fun f(\n a: Int\n): Int = a`): hasta su fin
            if ctype == "function":
                end_lineno = max(lineno, bisect_right(newlines or [], max(stop, match.end()) - 1) + 1)
            if language == "scala":   # Scala 3: `class A:` / `def f =` con el cuerpo indentado
                ind_end = _indent_block_end(kw_index, lineno, bisect_right(newlines or [], match.end() - 1) + 1)
                if ind_end > end_lineno:
                    end_lineno = ind_end
                    stop = (newlines[end_lineno - 1] if newlines and end_lineno - 1 < len(newlines)
                            else len(masked))
        else:
            stop = end_pos
        stop = min(max(stop, match.end()), match.end() + 100_000)
        calls = _find_calls_in_block(masked[match.end():stop], language)
    elif ptype in _IMPORT_TYPES:
        # un import no llama a nada ni llega al final del archivo: antes heredaba todas las
        # llamadas del archivo y salía en who_calls (gson: 58 % de las citas eran imports)
        end_lineno = lineno
        calls = []
    else:
        end_lineno = _find_block_end(lines, lineno, language)
        calls = None
    # el contenido se corta a 3000 caracteres: no hace falta unir más líneas que esas
    block_content = "\n".join(lines[lineno - 1:min(end_lineno, lineno + 3000)])
    if calls is None:
        calls = _find_calls_in_block(block_content, language)
    if len(block_content) > 3000:
        block_content = block_content[:3000] + "\n# ... [truncated]"

    return Capsule(
        id=_make_id(file_path, lineno, sig),
        type=ctype, name=name, file_path=file_path,
        start_line=lineno, end_line=end_lineno,
        language=language, signature=sig,
        content=block_content,
        calls=calls,
        properties={
            "lineas": end_lineno - lineno + 1,
            "module": module_name,
            **({"class": owner} if owner else {}),
        },
    )


def _brace_pairs(masked: str) -> dict[int, int]:
    """`{` -> su `}`, en una pasada por archivo (una llave sin cerrar no hace que cada
    símbolo recorra el resto del archivo)."""
    pairs: dict[int, int] = {}
    stack: list[int] = []
    for m in re.finditer(r"[{}]", masked):
        if m.group() == "{":
            stack.append(m.start())
        elif stack:
            pairs[stack.pop()] = m.start()
    for i in stack:   # sin cerrar: el cuerpo acaba en su propia línea, no en el final del archivo
        pairs[i] = i
    return pairs


def _brace_end(masked: str, pos: int, pairs: dict[int, int], expr_eq: bool = False,
               no_semi: bool = False) -> int | None:
    """Posición de la `}` que cierra el primer `{` desde `pos` (en el texto ya tapado). Un
    `;` antes de ningún `{` es una declaración sin cuerpo (`double area();`): None."""
    i = _body_open(masked, pos, expr_eq, no_semi)
    if i < 0:
        return None
    close = pairs.get(i, i)
    if expr_eq and _header_has_eq(masked, pos, i):
        # `= if (a) {…} else {…}`, `= try {…} catch (e) {…}`, `= a.b {…}.d {…}`: la expresión
        # sigue tras la `}` (antes el cuerpo acababa en la primera)
        while m := _EXPR_CHAIN.match(masked, close + 1):
            eol = masked.find("\n", m.end())
            j = masked.find("{", m.end(), eol if eol >= 0 else len(masked))
            if j < 0:   # `.toTypedArray()` / `else c()` sin bloque: hasta el fin de su línea
                close = (eol if eol >= 0 else len(masked)) - 1
                continue
            if pairs.get(j, j) <= close:
                break
            close = pairs.get(j, j)
        # cuerpo de expresión (`= …{…} + y()`): lo que sigue a la `}` en su línea es suyo
        eol = masked.find("\n", close)
        semi = masked.find(";", close, eol if eol >= 0 else len(masked))
        stop = semi if semi >= 0 else (eol if eol >= 0 else len(masked))
        if 0 < stop - close <= 300 and masked[close + 1:stop].strip():   # (no una línea generada
            close = stop - 1                                              # con mil defs: cuadrático)
    return close


def _indent_index(lines: list[str]) -> tuple[list[str], list[int], list[int]]:
    """(líneas, sangría, fin) por archivo: `fin[i]` = última línea con texto (1-based) del
    bloque más sangrado que la línea i+1. Una pasada con pila: antes cada declaración
    recorría su bloque (cuadrático con miles de `def` en un `object` o clases anidadas)."""
    ind = [len(t) - len(t.lstrip(" \t")) if t.strip() else -1 for t in lines]
    ends = list(range(1, len(lines) + 1))
    stack: list[int] = []
    last = 0
    for j, d in enumerate(ind):
        if d < 0:
            continue
        while stack and ind[stack[-1]] >= d:
            ends[stack.pop()] = last
        stack.append(j)
        last = j + 1
    for i in stack:
        ends[i] = last
    for i, e in enumerate(ends):
        ends[i] = max(e, i + 1)
    return lines, ind, ends


def _indent_block_end(index, lineno: int, head_line: int) -> int:
    """Fin de un bloque por indentación (Scala 3): la cabecera acaba en `:`, `=`, `=>` o
    `with` en la línea donde acaba la cabecera y la siguiente con texto está más sangrada
    que la declaración. Llega a la última línea más sangrada (y a su `end X`)."""
    if not index or head_line > len(index[0]):
        return lineno
    lines, ind, ends = index
    t = lines[head_line - 1].rstrip()[-12:]   # solo el final: la línea puede ser enorme
    if not re.search(r"(?:[:=]|=>|\bwith)$", t) or t.endswith("::"):
        return lineno
    base = ind[lineno - 1]
    if ind[head_line - 1] <= base:   # el bloque cuelga de la línea donde acaba la cabecera
        end = ends[head_line - 1]    # (`def f(\n  a: A\n)(b: B): T =` cierra a la sangría del def)
    else:                            # cabecera más sangrada: hasta volver a la del def
        end, j = head_line, head_line
        while j < len(lines) and (ind[j] < 0 or ind[j] > base):
            if ind[j] >= 0:
                end = j + 1
            j += 1
    if end <= head_line:
        return lineno
    j = end   # `end X` a la misma sangría que la declaración
    while j < len(lines) and ind[j] < 0:
        j += 1
    if j < len(lines) and ind[j] == base and re.match(r"\s*end\b", lines[j]):
        end = j + 1
    return end


def _header_has_eq(masked: str, pos: int, i: int) -> bool:
    """¿Hay un `=` de cuerpo de expresión entre la cabecera y el `{`? A profundidad 0: el de
    un valor por defecto (`f(a: Int = 1)`) o una anotación (`@A(x=1)`) no cuenta; `==`,
    `=>`, `<=`… tampoco. Sin esto un `else` de un `if` de fuera se pegaba a la función."""
    d = 0
    for k in range(pos, i):
        ch = masked[k]
        if ch in "([":
            d += 1
        elif ch in ")]":
            d = max(0, d - 1)
        elif (ch == "=" and d == 0 and masked[k + 1:k + 2] not in ("=", ">")
              and masked[k - 1:k] not in ("=", "!", "<")):   # `List<Int>= x` sí cuenta
            return True
    return False


_EXPR_CHAIN = re.compile(r"\s*(?:(?:else|catch|finally)\b|\??\.\w)")


# `fun f() = x` / `int F() => x;`: el `=` abre un cuerpo de expresión. En Rust, Go, Java o C
# un `=` antes del `{` es otra cosa (`where T: Iterator<Item = u8> {`)
_EXPR_EQ = {"kotlin", "scala", "csharp", "dart", "php", "javascript", "typescript"}


_NO_SEMI = {"kotlin", "swift", "scala"}
_CONT_END = tuple(",(:=>|&+-*/?.")
_CONT_START = ("{", "->", "=", ":", ".", "where", "throws", "rethrows", "async", "|", "&&", "||", "+", "?")


def _decl_continues(masked: str, nl: int) -> bool:
    """¿La declaración sigue tras el salto de línea `nl`? (lenguajes sin `;`)"""
    before = masked[max(0, nl - 200):nl].rstrip(" \t\r\x01")   # no el archivo entero: cuadrático
    if before.endswith(_CONT_END):
        return True
    rest = masked[nl + 1:nl + 200].lstrip(" \t\r\n\x01")
    return rest.startswith(_CONT_START)


def _body_open(masked: str, pos: int, expr_eq: bool = False, no_semi: bool = False) -> int:
    """Posición del `{` que abre el cuerpo tras la cabecera, o -(fin de la declaración)-1 si
    no tiene cuerpo de llaves. Salta `(...)`, `[...]` (`fn f(x: [T; 3])`); un `;`, un `=`
    (`fun f() = x`, `=> x;`) o un `}` (método de un protocol) antes del `{` = sin cuerpo."""
    depth = 0
    n = min(len(masked), pos + 4000)
    i = pos
    while i < n:
        ch = masked[i]
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        elif depth == 0:
            if ch == "{":
                return i
            if ch in ";}":
                return -i - 1
            if expr_eq and ch == "=" and masked[i + 1:i + 2] not in ("=", ">"):
                # `def a() = {` (Scala) / `fun a() =\n{`: el bloque es el cuerpo, no una
                # expresión de una línea (su cuerpo y sus llamadas acababan en la clase)
                j = i + 1
                while j < n and masked[j] in " \t\r\n":
                    j += 1
                if j < n and masked[j] == "{":
                    return j
                nl = masked.find("\n", i)
                semi = masked.find(";", i, n)   # acotado como el resto (Scala apenas usa `;`)
                # `= a +\n    b`: la expresión sigue mientras la línea acabe en operador
                while nl >= 0 and (semi < 0 or nl < semi) and nl < n and _decl_continues(masked, nl):
                    nl = masked.find("\n", nl + 1)
                ends = [x for x in (nl, semi) if x >= 0]
                # como mucho 2000 caracteres: en una línea generada con miles de `def f = x()`
                # cada uno recorría el resto de la línea (cuadrático)
                end = min(min(ends) if ends else len(masked), i + 2000)
                # `fun a() = run {` / `= Foo.bar(x) {`: la línea acaba abriendo una lambda
                # que es el cuerpo; hasta su `}`
                # `= if (a) { b() }\n else {…}`, `= xs.map { it } + y()`: el primer bloque a
                # profundidad 0 de la expresión; `_brace_end` sigue la cadena y su línea
                d = 0
                for k in range(i + 1, end):
                    ch2 = masked[k]
                    if ch2 in "([":
                        d += 1
                    elif ch2 in ")]":
                        d = max(0, d - 1)
                    elif ch2 == "{" and d == 0:
                        return k
                tail = masked[i:end].rstrip()   # `= F(x.map(v) {`: la lambda abierta al final
                if tail.endswith("{") and end == nl:
                    return i + len(tail) - 1
                return -end - 1
            if no_semi and ch == "\n" and not _decl_continues(masked, i):
                return -i - 1   # `func c(…) -> Int` de un protocol: sin cuerpo, acaba aquí
        i += 1
    return -pos - 1


def _is_comment(lines: list[str], lineno: int, language: str) -> bool:
    comment_prefix = _LANG_COMMENT.get(language, "//")
    if lineno < 1 or lineno > len(lines):
        return False
    line = lines[lineno - 1].strip()
    return line.startswith(comment_prefix)


def _build_signature(language: str, ptype: str, name: str, params: str) -> str:
    keyword_map = {
        "javascript": "function", "typescript": "function", "go": "func",
        "rust": "fn", "java": "def", "ruby": "def", "c": "func", "cpp": "func",
        "csharp": "def", "php": "function", "swift": "func", "kotlin": "fun",
        "scala": "def", "dart": "func", "lua": "function", "r": "function",
        "elixir": "def", "haskell": "func", "perl": "sub", "julia": "function",
        "objectivec": "def", "shell": "function", "sql": "FUNCTION",
    }
    kw = keyword_map.get(language, "def")

    if ptype == "class":
        return f"class {name}"
    if ptype in ("struct", "enum"):
        return f"{ptype} {name}"
    if ptype in ("import", "require", "use", "import_block", "include", "using"):
        return f"import {name}"

    params_fmt = params[:120] if len(params) <= 120 else params[:117] + "..."
    return f"{kw} {name}({params_fmt})"


_BRACE_BRACKET_RE = re.compile(r"[{}]")


def _find_block_end(lines: list[str], start_lineno: int, language: str) -> int:
    if start_lineno < 1 or start_lineno > len(lines):
        return min(start_lineno + 10, len(lines))

    brace_langs = {"javascript", "typescript", "go", "rust", "java", "c", "cpp", "csharp",
                   "php", "swift", "kotlin", "scala", "dart", "objectivec", "perl", "shell"}

    if language in brace_langs:
        return _find_block_end_brace(lines, start_lineno, len(lines))

    if language in ("ruby", "lua", "elixir", "julia"):
        return _find_block_end_keyword(lines, start_lineno, len(lines))

    if language == "sql":
        return _find_block_end_sql(lines, start_lineno, len(lines))

    return min(start_lineno + 10, len(lines))


def _find_block_end_brace(lines: list[str], start: int, total: int) -> int:
    max_scan = min(start - 1 + 20_000, total)   # con 200, un cuerpo largo acababa en start+20
    depth = 1
    for lineno in range(start + 1, max_scan + 1):
        line = lines[lineno - 1]
        opens = line.count("{")
        closes = line.count("}")
        if opens == 0 and closes == 0:
            continue
        depth += opens - closes
        if depth <= 0:
            return lineno
    return min(start + 20, total)


def _find_block_end_keyword(lines: list[str], start: int, total: int) -> int:
    base_indent = len(lines[start - 1]) - len(lines[start - 1].lstrip())
    max_scan = min(start - 1 + 200, total)
    for lineno in range(start + 1, max_scan + 1):
        line = lines[lineno - 1]
        if "end" not in line:
            continue
        stripped = line.lstrip()
        if not stripped:
            continue
        indent = len(line) - len(stripped)
        if indent >= base_indent and stripped == "end":
            return lineno
    return min(start + 30, total)


_SQL_BEGIN_RE = re.compile(r"\bBEGIN\b", re.IGNORECASE)
# "END IF/LOOP/WHILE/CASE" cierra esos bloques, no un BEGIN — no cuenta.
_SQL_END_RE = re.compile(r"\bEND\b(?!\s*(IF|LOOP|WHILE|CASE)\b)", re.IGNORECASE)


def _find_block_end_sql(lines: list[str], start: int, total: int) -> int:
    max_scan = min(start - 1 + 200, total)
    depth = 1
    for lineno in range(start + 1, max_scan + 1):
        line = lines[lineno - 1]
        depth += len(_SQL_BEGIN_RE.findall(line)) - len(_SQL_END_RE.findall(line))
        if depth <= 0:
            return lineno
    return min(start + 30, total)


def _find_calls_in_block(content: str, language: str) -> list[str]:
    call_patterns = {
        "javascript": r"(?<!\w)(\w+)\s*\(",
        "typescript": r"(?<!\w)(\w+)\s*\(",
        "go": r"(?<!\w)(\w+)\s*\(",
        "rust": r"(?<!\w)(\w+)\s*\(",   # `println!(` no casa (el `!`): las macros no son llamadas
        "java": r"(?<!\w)(\w+)\s*\(|::(\w+)",   # `Foo::bar` también usa bar
        # `x.metodo`, `metodo(` y `metodo arg` al empezar la sentencia (Ruby llama sin paréntesis)
        "ruby": r"(?m)\.(\w+[?!]?)|(\w+[?!]?)\(|^[ \t]*(\w+[?!]?)(?:[ \t]+(?=[\w\x22':@\[])(?!(?:if|unless|while|until|and|or|rescue|then|do)\b)|[ \t]*$)",
        "c": r"(?<!\w)(\w+)\s*\(",
        "cpp": r"(?<!\w)(\w+)\s*\(",
        "csharp": r"(?<!\w)(\w+)\s*\(",
        "php": r"(?<!\w)(\w+)\s*\(",
        # lambda final sin paréntesis: `lock.withLock { … }`, `test { … }` (okhttp: withLock
        # salía sin llamadores). Solo nombres en minúscula (`: Tipo {` no es llamada); en
        # Swift, solo como sentencia (`q.async {`, `.response {`): `if x == nil {` no lleva paréntesis
        # (la sentencia, en un lookahead: sin consumir `a.request(x).validate {` se ve request)
        "swift": (r"(?<!\w)(\w+)\s*\(|\n(?=[ \t]*(?!(?:if|guard|switch|for|while|case|else|return|let|var|repeat|"
                  r"defer|do|catch|try|await|throw)\b)\.?(?:[\w?!]+(?:\([^()\n]*\))?\.)*([a-z]\w*)[ \t]*\{)"
                  # `let x = m.withLock {` (no `if let x = y {`: ahí y no es una llamada)
                  r"|\n(?=[ \t]*(?:let|var)[ \t]+\w+(?:[ \t]*:[^=\n]*)?[ \t]*=[ \t]*\$?"
                  r"(?:[\w?!]+(?:\([^()\n]*\))?\.)*([a-z]\w*)[ \t]*\{)"),
        # (`class X : S by delegate {`, `extends B with mixin {` no son llamadas)
        "kotlin": r"(?<!\w)(\w+)\s*\(|::(\w+)|(?<!\bby (?!lazy\b))(?<!\bwith )\b([a-z]\w*)[ \t]*\{",
        "scala": r"(?<!\w)(\w+)\s*\(|(?<!\bwith )(?<!\bnew )\b([a-z]\w*)[ \t]*\{",
        "dart": r"(?<!\w)(\w+)\s*\(",
        "lua": r"(?<!\w)(\w+)\s*\(",
        "r": r"(?<!\w)(\w+)\s*\(",
        "elixir": r"(?<!\w)(\w+[?!]?)\s*\(",   # `valid?(`, `push!(`
        "haskell": r"(\w+)\s",
        "perl": r"(?<!\w)(\w+)\s*\(",
        "julia": r"(?<!\w)(\w+!?)\s*\(",
        "objectivec": r"\[\w+\s+(\w+)",
        # la orden de cada sentencia (antes cualquier palabra seguida de espacio)
        "shell": r"(?m)(?:^|[;&|({`]|\$\()[ \t]*([A-Za-z_][\w-]*)",
        "sql": r"\bEXEC(?:UTE)?\s+(\w+)|\bCALL\s+(\w+)",
    }
    pattern = call_patterns.get(language, r"(?<!\w)(\w+)\s*\(")
    stopwords = {"if", "for", "while", "switch", "return", "new", "throw", "catch",
                 "else", "case", "default", "import", "require", "print", "fmt", "log",
                 "super", "this", "self", "sizeof", "typeof", "void", "println"}
    stopwords |= {"fn", "func", "match", "catch", "synchronized", "elif", "foreach", "using", "pub"}
    brace_kw: set = set()
    if language in ("kotlin", "scala", "swift"):
        # palabras clave antes de `{`; solo cuentan para `x {`: `set(…)`, `init(…)` sí son llamadas
        brace_kw = {"try", "finally", "init", "object", "get", "set", "do", "constructor",
                      "companion", "when", "where", "yield", "defer", "repeat", "deinit",
                      "willSet", "didSet", "class", "interface", "enum", "struct", "extension",
                      "protocol", "trait", "package", "then", "in", "var", "val", "with"}
        if language == "swift":   # en Kotlin `x.let {` y `by lazy {` sí son llamadas
            brace_kw |= {"let", "lazy", "true", "false", "nil"}
        stopwords.add("class")    # `Foo::class`
    if language == "java":
        stopwords.add("class")
    if language == "rust":   # constructores de enum, no funciones
        stopwords |= {"Some", "Ok", "Err", "Box"}
    if language == "ruby":
        stopwords |= {"def", "end", "do", "then", "elsif", "unless", "until", "when", "in", "begin",
                      "rescue", "ensure", "yield", "not", "and", "or", "class", "module", "puts",
                      "next", "break", "retry", "redo", "private", "protected", "public", "true",
                      "false", "nil", "self", "super", "__method__",
                      # modificadores delante de `def` (`private_class_method def self.mk`)
                      "private_class_method", "module_function", "memoize", "memo_wise",
                      "override", "sig", "abstract"}
    if language == "shell":
        stopwords |= {"then", "fi", "do", "done", "esac", "in", "function", "local", "export",
                      "declare", "readonly", "echo", "printf", "set", "shift", "true", "false",
                      "until", "time", "exit", "cd", "test"}
    if language in ("lua", "elixir", "julia"):
        stopwords |= {"function", "end", "do", "and", "or", "not", "fn", "when", "elseif", "until"}
    # en orden de aparición y con tope alto: con `sorted(...)[:10]` una función con 300
    # llamadas solo guardaba las 10 primeras del alfabeto
    calls: dict = {}
    for m in re.finditer(pattern, content):
        gi = next((i for i, g in enumerate(m.groups(), 1) if g), None)   # varios grupos (sql, ruby)
        if gi is None:
            continue
        name = m.group(gi)
        if m.start(gi) > 0 and content[m.start(gi) - 1] == "@":   # anotación `@Foo(`, no llamada
            continue
        if brace_kw and name in brace_kw and content[m.end(gi):m.end(gi) + 20].lstrip(" \t")[:1] == "{":
            continue
        if name and name not in stopwords and len(name) >= 2:
            calls[name] = None
    return list(calls)[:1000]


def _extract_heuristic(content: str, file_path: str, language: str) -> list[Capsule]:
    """Fallback: detecta funciones por indentación de keywords universales."""
    module_name = Path(file_path).stem
    capsules = []
    lines = content.split("\n")

    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "//", "/*", "*", ";")):
            continue

        m = re.match(_FUNC_DECORATION, stripped)
        if not m:
            continue

        kw = m.group()
        sig = stripped[:200]
        end = _find_block_end(lines, i, language)

        block = "\n".join(lines[i - 1:end])
        if len(block) > 3000:
            block = block[:3000] + "\n# ... [truncated]"

        capsules.append(Capsule(
            id=_make_id(file_path, i, sig),
            type="class" if kw in ("class", "struct", "interface") else "function",
            name=f"__{module_name}_L{i}",
            file_path=file_path,
            start_line=i, end_line=end,
            language=language, signature=sig,
            content=block,
            properties={"lineas": end - i + 1, "module": module_name},
        ))

    return capsules


def extract_html_css(content: str, file_path: str, language: str) -> list[Capsule]:
    """Extrae estructura de HTML/CSS: tags, clases, meta tags, selectores."""
    module_name = Path(file_path).stem
    capsules = []

    if language == "html":
        caps = _parse_html(content, file_path, module_name)
    else:
        caps = _parse_css(content, file_path, module_name)

    capsules.extend(caps)
    return capsules


def _parse_html(content: str, file_path: str, module_name: str) -> list[Capsule]:
    capsules = []
    tags = re.findall(r"<\s*(\w+)", content)
    tag_counts: dict[str, int] = {}
    for t in tags:
        tag_counts[t] = tag_counts.get(t, 0) + 1

    classes = set()
    for m in re.finditer(r'class=["\x27]([^"\x27]+)["\x27]', content):
        classes.update(c.strip() for c in m.group(1).split())

    meta_tags: dict[str, str] = {}
    for m in re.finditer(r'<meta\s+([^>]+)>', content):
        attrs = m.group(1)
        name = re.search(r'name=["\x27]([^"\x27]+)["\x27]', attrs)
        prop = re.search(r'property=["\x27]([^"\x27]+)["\x27]', attrs)
        content_attr = re.search(r'content=["\x27]([^"\x27]+)["\x27]', attrs)
        key = (name or prop)
        if key and content_attr:
            meta_tags[key.group(1)] = content_attr.group(1)

    json_lds = re.findall(r'<script\s[^>]*type=["\x27]application/ld\+json["\x27][^>]*>(.*?)</script>', content, re.DOTALL)

    headings = re.findall(r"<(h[1-6])\b[^>]*>(.*?)</h[1-6]>", content)
    heading_texts = [f"{h.upper()}: {t.strip()[:100]}" for h, t in headings[:10]]

    html_capsule = Capsule(
        id=_make_id(file_path, 1, "html_structure"),
        type="document",
        name=f"{module_name}.html",
        file_path=file_path,
        start_line=1, end_line=content.count("\n") + 1,
        language="html",
        signature=f"[html] {module_name}",
        content=content[:3000],
        properties={
            "tags": ", ".join(f"{t}({c})" for t, c in sorted(tag_counts.items())),
            "css_classes": ", ".join(sorted(classes)[:30]),
            "meta_tags": ", ".join(f"{k}={v}" for k, v in meta_tags.items()),
            "headings": ", ".join(heading_texts),
            "json_ld": json_lds[0][:500] if json_lds else "",
            "chars": len(content),
        },
    )
    capsules.append(html_capsule)
    return capsules


def _parse_css(content: str, file_path: str, module_name: str) -> list[Capsule]:
    selectors = re.findall(r"([.#@]?[a-zA-Z][\w-]*)\s*\{", content)
    colors = re.findall(r"(#[0-9a-fA-F]{3,8}|rgba?\([^)]+\)|hsla?\([^)]+\))", content)
    fonts = re.findall(r"font-family\s*:\s*([^;]+);", content)
    media_queries = re.findall(r"@media\s+([^{]+)\{", content)

    css_capsule = Capsule(
        id=_make_id(file_path, 1, "css_structure"),
        type="document",
        name=f"{module_name}.css",
        file_path=file_path,
        start_line=1, end_line=content.count("\n") + 1,
        language="css",
        signature=f"[css] {module_name}",
        content=content[:3000],
        properties={
            "selectors": ", ".join(sorted(set(selectors))[:30]),
            "colors": ", ".join(sorted(set(colors))[:20]),
            "fonts": ", ".join(f.strip() for f in fonts[:10]),
            "media_queries": ", ".join(mq.strip() for mq in media_queries[:5]),
            "chars": len(content),
        },
    )
    return [css_capsule]
