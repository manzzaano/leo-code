"""Bloques que cierran con `end` (Ruby, Lua, Elixir, Julia), SQL y shell: strings y
comentarios a tapar y fin de cada bloque.

Antes el fin era el primer `end` con sangría >= la del `def`: el `end` de un `if` interno
cortaba el método, una función de una línea se alargaba hasta otro `end` y más de 200 líneas
caían en start+30. Ahora se cuentan aperturas frente a `end` sobre el texto ya tapado.
"""

import re
from bisect import bisect_right

_DQ = r'"(?:\\.|[^"\\\n])*"'
_SQ = r"'(?:\\.|[^'\\\n])*'"


def mask_parts(language: str) -> list[str] | None:
    """Patrones de strings y comentarios de los lenguajes sin `//` ni `/* */` (None: el resto)."""
    if language == "ruby":
        return [r"^=begin\b[\s\S]*?(?:^=end\b[^\n]*|\Z)",
                # heredoc: <<~EOS ... EOS (se tapa también el resto de la línea que lo abre);
                # no tras un valor: `1<<SHIFT` es un desplazamiento
                r"(?<![\w)\]])<<[~-]?(?P<rq>['\x22`]?)(?P<rhd>[A-Z_]\w*)(?P=rq)[^\n]*\n[\s\S]*?"
                r"(?:^[ \t]*(?P=rhd)\b|\Z)",
                # %q{…} %w[…] %r(…) %(…): un `#` o un `end` dentro no son código
                r"(?<![\w)\]])%[qQwWiIrsx]?(?:\{[^}]*\}|\[[^\]]*\]|\([^)]*\)|<[^>]*>|\|[^|\n]*\||![^!\n]*!)",
                # regex literal donde empieza una expresión (`=~ /end/`, `split(/#/)`)
                r"(?<=[(,=~;|&!])[ \t]*/(?:\\.|[^/\\\n])+/[imxo]*",
                r"(?<=\bwhen)[ \t]+/(?:\\.|[^/\\\n])+/[imxo]*",
                _DQ, _SQ, r"#[^\n]*"]
    if language == "lua":
        return [r"--\[(?P<lc>=*)\[[\s\S]*?(?:\](?P=lc)\]|\Z)",
                r"\[(?P<ls>=*)\[[\s\S]*?(?:\](?P=ls)\]|\Z)",
                _DQ, _SQ, r"--[^\n]*"]
    if language == "elixir":
        # sigils `~r/…/`, `~s(…)`, `~w[…]`, `~H"""…"""`: un `do`/`end`/`#` dentro no es código
        sigil = (r"~[a-zA-Z]\w*(?:\x22\x22\x22[\s\S]*?(?:\x22\x22\x22|\Z)|'''[\s\S]*?(?:'''|\Z)"
                 # sin cerrar llegan al final (como los heredocs): si no, cada `~s(` volvía a
                 # recorrer el resto del archivo (50.000 `~s(`: 106 s)
                 r"|/(?:\\.|[^/\\\n])*/|\((?:\\.|[^)\\])*(?:\)|\Z)|\[(?:\\.|[^\]\\])*(?:\]|\Z)"
                 r"|\{(?:\\.|[^}\\])*(?:\}|\Z)|\|(?:\\.|[^|\\\n])*\||\x22(?:\\.|[^\x22\\])*(?:\x22|\Z)"
                 r"|'(?:\\.|[^'\\])*(?:'|\Z)|<(?:\\.|[^>\\])*(?:>|\Z))[a-zA-Z]*")
        return [sigil, r'"""[\s\S]*?(?:"""|\Z)', r"'''[\s\S]*?(?:'''|\Z)", _DQ, _SQ, r"#[^\n]*"]
    if language == "julia":
        # `A'` es trasponer: comilla simple solo como carácter ('a', '\n')
        return [r"#=[\s\S]*?(?:=#|\Z)", r'"""[\s\S]*?(?:"""|\Z)', _DQ,
                r"'(?:\\.|[^'\\\n])'", r"#[^\n]*"]
    if language == "shell":
        # `$#` y `${#x}` no son comentarios
        # heredoc `cat <<EOF … EOF` (no `<<<`, que es un here-string de una línea)
        # `$((1<<2))` / `1 << n` es aritmética: no tras valor, delimitador que empieza por letra,
        # y no dentro de `(( … ))`
        return [r"(?<![<\w)\]$])<<-?(?!<)[ \t]*(?P<sq>['\x22]?)(?P<shd>[A-Za-z_]\w*)(?P=sq)"
                r"(?![^\n]*\)\))[^\n]*\n[\s\S]*?"
                r"(?:^[ \t]*(?P=shd)[ \t]*$|\Z)",
                _DQ, r"'[^'\n]*'", r"(?<![$\w{])#[^\n]*"]
    if language == "sql":
        return [r"/\*[\s\S]*?(?:\*/|\Z)", r"'(?:''|[^'\n])*'", r"--[^\n]*"]
    return None


_W = r"(?<![\w.:$@])"   # palabra clave, no método (`x.end`), símbolo (`:end`) ni variable

# `(?!:)`: `class: "x"` o `if: :ok` son claves de hash, no bloques
_RUBY_OPEN = re.compile(_W + r"(?:def|class|module|begin|case|do)\b(?!:)")
# if/unless/while/until/for abren bloque solo al empezar la sentencia (`x = if c`); a final
# de línea son modificadores (`return if x`)
_RUBY_STMT = re.compile(r"(?:^|[=(;]|\|\||&&|\bthen\b)[ \t]*(?:if|unless|while|until|for)\b(?!:)")
_RUBY_LOOP = re.compile(r"^[ \t]*(?:while|until|for)\b.*\bdo\b")
# `def x = expr` (endless) y `def x(a) = expr` no tienen `end`
# (`def name=(v)` es un setter con cuerpo: el `=` va pegado al nombre)
_RUBY_ENDLESS = re.compile(r"^[ \t]*def\s+(?:[\w.]+[?!]?|(?:\w+\.)?[-+*/%<>=!~^&|\[\]@]+)"
                           r"(?:\s*\([^)]*\)\s*|\s+)=(?![=~>(])")
_END = re.compile(_W + r"end\b(?!:)")

_LUA_OPEN = re.compile(_W + r"(?:function|do|if|repeat)\b")
_LUA_CLOSE = re.compile(_W + r"(?:end|until)\b")

_EX_OPEN = re.compile(_W + r"(?:do\b(?!:)|fn\b)")

_JL_OPEN = re.compile(_W + r"(?:function|macro|module|baremodule|struct|if|for|while|let|"
                      r"begin|try|do|quote)\b|" + _W + r"(?:abstract|primitive)\s+type\b")
_JL_TOKEN = re.compile(r"[\[\]()]|" + _W + r"end\b")
_CONT = re.compile(r"(?:[=+\-*/,|&<>(\[{?:]|\|>|&&|\|\|)\s*$")   # la línea sigue en la siguiente


def _events(line: str, language: str, brackets: int) -> tuple[list[tuple[int, int]], int]:
    """Aperturas (+1) y cierres (-1) de una línea, por posición: `end.each do` cierra y abre
    en ese orden. Julia: devuelve también los corchetes abiertos (`a[end]` no cierra)."""
    ev: list[tuple[int, int]] = []
    if language == "ruby":
        loop = _RUBY_LOOP.match(line)
        endless = _RUBY_ENDLESS.match(line)
        for m in _RUBY_OPEN.finditer(line):
            word = m.group()
            if endless and word == "def" and m.start() < endless.end():
                continue   # `def x = expr`: sin `end`
            if loop and word == "do":
                loop = None   # `while c do`: el `do` es del while
                continue
            ev.append((m.start(), 1))
        for m in _RUBY_STMT.finditer(line):
            ev.append((m.end() - 1, 1))
        ev += [(m.start(), -1) for m in _END.finditer(line)]
    elif language == "lua":
        ev = [(m.start(), 1) for m in _LUA_OPEN.finditer(line)] + \
             [(m.start(), -1) for m in _LUA_CLOSE.finditer(line)]
    elif language == "elixir":
        ev = [(m.start(), 1) for m in _EX_OPEN.finditer(line)] + \
             [(m.start(), -1) for m in _END.finditer(line)]
    elif language == "julia":
        toks = [(m.start(), m.group()) for m in _JL_TOKEN.finditer(line)] + \
               [(m.start(), "open") for m in _JL_OPEN.finditer(line)]
        for pos, t in sorted(toks):
            if t in ("[", "("):
                brackets += 1
            elif t in ("]", ")"):
                brackets = max(0, brackets - 1)
            elif brackets == 0:
                ev.append((pos, 1 if t == "open" else -1))
    ev.sort()
    return ev, brackets


def block_ends(mlines: list[str], language: str) -> tuple[dict[int, int], set[int]]:
    """En una pasada por archivo: {línea que abre: línea que la cierra} (la apertura más
    externa de cada línea) y las líneas con alguna apertura. Antes cada definición recorría
    el resto del archivo: con miles de bloques sin cerrar era cuadrático (5000: 30 s)."""
    ends: dict[int, int] = {}
    opening: set[int] = set()
    stack: list[int] = []
    brackets = 0
    for i, line in enumerate(mlines, 1):
        ev, brackets = _events(line, language, brackets)
        for _, kind in ev:
            if kind > 0:
                stack.append(i)
                opening.add(i)
            elif stack:
                ends[stack.pop()] = i   # el último pop de una línea es su apertura más externa
    return ends, opening


def block_end(index: tuple[dict[int, int], set[int]], mlines: list[str], start: int,
              language: str) -> int:
    """Última línea (1-based) del bloque que abre la línea `start`. Sin apertura en esa línea
    (`def x = 1`, `def x, do: y`, `f(x) = …`) o sin cerrar: `start`."""
    ends, opening = index
    if start in opening:
        return ends.get(start, start)
    line = mlines[start - 1]
    total = len(mlines)
    # Elixir `def f(a),\n    do: expr`: la forma corta sigue en la línea siguiente
    if language == "elixir" and line.rstrip().endswith(",") and start < total \
            and mlines[start].lstrip().startswith("do:"):
        return start + 1
    # cabecera de varias líneas (`defp f(%Conn{\n …\n }) do`): el bloque lo abre la línea
    # donde se cierran sus paréntesis
    head = 0
    j = start
    while j <= min(total, start + 50):
        cur = mlines[j - 1]
        head += cur.count("(") + cur.count("[") + cur.count("{") \
            - cur.count(")") - cur.count("]") - cur.count("}")
        if j > start and j in opening:
            return ends.get(j, j)
        # Julia `f(x) =\n    expr` o con paréntesis abiertos: la expresión sigue debajo
        # (las líneas en blanco no cortan la continuación)
        if head <= 0 and not (language == "julia" and (_CONT.search(cur) or not cur.strip())):
            break
        j += 1
    return min(j, total) if language == "julia" else start


_DOLLAR = re.compile(r"\$(\w*)\$")
_SQL_TOK = re.compile(r"(?i)\b(?:BEGIN|CASE|END|CREATE)\b|;")
_SQL_SCAN = 200_000   # caracteres: una sentencia sin cerrar no recorre el resto del archivo
_SQL_BEGIN = re.compile(r"(?i)\b(?:BEGIN|CASE)\b(?!\s+(?:TRANSACTION|WORK)\b)")
_SQL_END = re.compile(r"(?i)\bEND\b(?!\s+(?:IF|LOOP|WHILE|REPEAT|FOR)\b)")


def sql_end(masked: str, pos: int, newlines: list[int], start: int) -> int:
    """Fin de un CREATE: el `$$` que cierra el cuerpo (PL/pgSQL), el END de su BEGIN o el
    primer `;`. Antes empezaba con profundidad 1 y además sumaba el BEGIN: no cerraba."""
    def line_of(off: int) -> int:
        return bisect_right(newlines, off - 1) + 1

    limit = min(len(masked), pos + _SQL_SCAN)
    semi = masked.find(";", pos, limit)
    dollar = _DOLLAR.search(masked, pos, limit)
    if dollar and (semi < 0 or dollar.start() < semi):
        close = masked.find(dollar.group(0), dollar.end(), limit)
        return line_of(close) if close >= 0 else start
    depth = 0
    seen = False
    for m in _SQL_TOK.finditer(masked, pos, limit):
        tok = m.group().upper()
        off = m.start()
        if tok == "CREATE":
            if off > pos:   # la sentencia siguiente: esta no cerró (no recorrer el resto)
                return max(start, line_of(off) - 1)
            continue
        if tok == ";":
            if depth == 0:
                return line_of(off)
            continue
        if tok in ("BEGIN", "CASE") and _SQL_BEGIN.match(masked, off):
            depth += 1
            seen = True
        elif tok == "END" and _SQL_END.match(masked, off):
            depth -= 1
            if seen and depth == 0:
                nxt = masked.find(";", off)
                return line_of(nxt if 0 <= nxt < off + 40 else off)
    return start


_HEADERS = {
    "ruby": re.compile(r"(?m)^[ \t]*def\s+(?:\w+\.)?(?:[\w?!=]+|[-+*/%<>=!~^&|\[\]@]+)"),
    "lua": re.compile(r"(?m)^[ \t]*(?:local\s+)?function\s+[\w.:]+|^[ \t]*(?:local\s+)?[\w.:]+\s*=\s*function"),
    "elixir": re.compile(r"(?m)^[ \t]*(?:def|defp|defmacro|defmacrop|defguard|defguardp|defdelegate)\s+[\w?!]+"),
    "julia": re.compile(r"(?m)^[ \t]*(?:function|macro)\s+[\w.!]+|^[ \t]*\w+!?(?=\s*\([^()\n]*\)\s*=(?![=>]))"),
}


def strip_headers(block: str, language: str) -> str:
    # relleno \x01, no espacios: `x = function` tapado con espacios dejaba un `(` suelto que
    # parecía la llamada de la palabra anterior (`then(`)
    rx = _HEADERS.get(language)
    return rx.sub(lambda m: "\x01" * len(m.group(0)), block) if rx else block
