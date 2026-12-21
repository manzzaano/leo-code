// Oráculo TS INDEPENDIENTE: re-deriva el grafo de llamadas con el COMPILADOR TypeScript
// (Microsoft tsc, parser distinto al tree-sitter de leo). Por símbolo function/method/class
// recoge los callees: CallExpression y NewExpression con callee Identifier (foo()) o
// PropertyAccess (obj.foo()), y elementos JSX en mayúscula. Tagged templates NO cuentan.
// Los tipos (interface/type/enum/namespace) son símbolos sin callees.
// Salida: JSON {archivo: [[name, line, [calls...]], ...]} por stdout.
//
// Uso:  node benchmark/ts_oracle.js <repo_dir>
const ts = require("typescript");
const fs = require("fs");
const path = require("path");

function walkFiles(dir, out) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    if (e.name === "node_modules" || e.name === ".git") continue;
    const p = path.join(dir, e.name);
    if (e.isDirectory()) walkFiles(p, out);
    else if (/\.tsx?$/.test(e.name) && !/\.d\.ts$/.test(e.name)) out.push(p);
  }
}

// Recorridos con pila explícita: la recursión desbordaba la pila de node en archivos muy
// anidados del repo de TypeScript (RangeError en CI). El orden no importa: son conjuntos.
function walk(root, visit) {
  const stack = [root];
  while (stack.length) {
    const n = stack.pop();
    visit(n);
    ts.forEachChild(n, (ch) => { stack.push(ch); });
  }
}

// Alias de imports relativos (`import { a as b } from './x'`): `b()` es una llamada a `a`.
// Misma regla en parser_ts.py (_imports): solo nombres importados de un archivo relativo.
let ALIAS = new Map();
function aliasesOf(sf) {
  const m = new Map();
  for (const st of sf.statements) {
    if (!ts.isImportDeclaration(st) || !ts.isStringLiteral(st.moduleSpecifier)
        || !st.moduleSpecifier.text.startsWith(".") || !st.importClause) continue;
    const nb = st.importClause.namedBindings;
    if (nb && ts.isNamedImports(nb))
      for (const e of nb.elements)
        if (e.propertyName && ts.isIdentifier(e.propertyName)) m.set(e.name.text, e.propertyName.text);
  }
  return m;
}
// …salvo que un parámetro de una función que la contiene se llame igual (lo tapa)
function shadowed(n, name) {
  for (let p = n.parent; p; p = p.parent)
    if (ts.isFunctionLike(p) && p.parameters && p.parameters.some((q) => ts.isIdentifier(q.name) && q.name.text === name))
      return true;
  return false;
}
const un = (s, n) => (ALIAS.has(s) && !shadowed(n, s) ? ALIAS.get(s) : s);

function callsIn(node) {
  const out = new Set();
  walk(node, (n) => {
    if (ts.isCallExpression(n) || ts.isNewExpression(n)) {
      const c = n.expression;
      if (ts.isIdentifier(c)) out.add(un(c.text, n));
      else if (ts.isPropertyAccessExpression(c)) out.add(c.name.text);
    } else if (ts.isJsxOpeningElement(n) || ts.isJsxSelfClosingElement(n)) {
      const t = n.tagName;
      const nm = ts.isIdentifier(t) ? t.text : (ts.isPropertyAccessExpression(t) ? t.name.text : "");
      // mayúscula: la del nombre escrito (`<div>` es HTML); el alias se deshace después
      if (/^[A-Z]/.test(nm)) out.add(ts.isIdentifier(t) ? un(nm, n) : nm);
    }
  });
  return [...out];
}

// Initializer que cuenta como "función con nombre": arrow/function directa, o envuelta
// en un wrapper que devuelve la función. Espejo exacto de _fn_value en parser_ts.py
// (lista blanca: useMemo/findIndex devuelven un valor, no una función).
const ROUTE_RECV = new Set(["app", "router", "server"]);
const ROUTE_VERBS = new Set(["get", "post", "put", "patch", "delete", "all"]);
const ROUTE_PATH = /^\/[\w\-\/:.{}*]*$/;
const FN_WRAPPERS = new Set(["useCallback", "memo", "forwardRef", "observer", "useEventCallback", "useMemoizedFn"]);
function fnValue(init) {
  if (!init) return null;
  if (ts.isArrowFunction(init) || ts.isFunctionExpression(init)) return init;
  if (ts.isCallExpression(init)) {
    const c = init.expression;
    const callee = ts.isIdentifier(c) ? c.text : (ts.isPropertyAccessExpression(c) ? c.name.text : "");
    if (!FN_WRAPPERS.has(callee)) return null;
    for (const a of init.arguments) {
      if (ts.isArrowFunction(a) || ts.isFunctionExpression(a)) return a;
    }
  }
  return null;
}

const repo = process.argv[2];
const files = [];
walkFiles(repo, files);
const result = {};
for (const f of files) {
  let sf;
  // Saltos como los ve leo (Python `read_text`: \r\n y \r → \n); si no, un nombre computado
  // de varias líneas (`[\r\n  {…}\r\n]`) difiere solo por el \r.
  try { sf = ts.createSourceFile(f, fs.readFileSync(f, "utf8").replace(/\r\n?/g, "\n"), ts.ScriptTarget.Latest, true); }
  catch { continue; }
  // Sintaxis inválida (tests de recuperación de errores del compilador): cada parser se
  // recupera a su manera, no hay verdad que comparar.
  if (sf.parseDiagnostics && sf.parseDiagnostics.length) continue;
  ALIAS = aliasesOf(sf);
  // Línea = nº de \n antes de pos + 1, como las filas de tree-sitter: tsc también cuenta
  // U+2028/U+2029 como salto y desalinearía la clave (archivo, nombre, línea).
  const nls = [];
  for (let i = sf.text.indexOf("\n"); i !== -1; i = sf.text.indexOf("\n", i + 1)) nls.push(i);
  const lineOf = (pos) => { let lo = 0, hi = nls.length; while (lo < hi) { const m = (lo + hi) >> 1; if (nls[m] < pos) lo = m + 1; else hi = m; } return lo + 1; };
  const syms = [];
  walk(sf, (n) => {
    let name = null;
    const extra = [];
    // Con cuerpo: abstract y overloads son firmas, y leo aún no las indexa.
    if (ts.isFunctionDeclaration(n) && n.name && n.body) name = n.name.text;
    // `.text` resuelve los escapes unicode del nombre (como parser_ts.py); los computados no tienen `.text`
    // get/set y constructor también: en tree-sitter son method_definition, como un método
    else if ((ts.isMethodDeclaration(n) || ts.isGetAccessorDeclaration(n) || ts.isSetAccessorDeclaration(n))
             && n.name && n.body)
      name = (ts.isIdentifier(n.name) || ts.isPrivateIdentifier(n.name)) ? n.name.text : n.name.getText(sf);
    else if (ts.isConstructorDeclaration(n) && n.body) name = "constructor";
    else if (ts.isClassDeclaration(n) && n.name) name = n.name.text;
    // Funciones declaradas como variable u objeto de funciones (const f = () => …,
    // const f = useCallback(() => …), { jobs: () => … }): misma regla en parser_ts.py.
    else if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && fnValue(n.initializer)) name = n.name.text;
    // Clave con nombre: `[K]: …` y `"a-b": …` no son símbolos, tampoco en parser_ts.py.
    else if (ts.isPropertyAssignment(n) && ts.isIdentifier(n.name) && fnValue(n.initializer)) name = n.name.text;
    // Campos de clase y asignaciones con función: misma regla en parser_ts.py.
    else if (ts.isPropertyDeclaration(n) && fnValue(n.initializer)
             && (ts.isIdentifier(n.name) || ts.isPrivateIdentifier(n.name))) name = n.name.text;
    else if (ts.isBinaryExpression(n) && n.operatorToken.kind === ts.SyntaxKind.EqualsToken
             && fnValue(n.right)) {
      const l = n.left;
      const nm = ts.isIdentifier(l) ? l.text : (ts.isPropertyAccessExpression(l) ? l.name.text : null);
      if (nm && nm !== "exports") name = nm;
    }
    // Ruta de servidor como sentencia (`app.get('/api/x', h)`): misma regla en parser_ts.py.
    else if (ts.isExpressionStatement(n) && ts.isCallExpression(n.expression)
             && ts.isPropertyAccessExpression(n.expression.expression)
             && ts.isIdentifier(n.expression.expression.expression)
             && ROUTE_RECV.has(n.expression.expression.expression.text)
             && ROUTE_VERBS.has(n.expression.expression.name.text)) {
      const a = n.expression.arguments;
      if (a.length && (ts.isStringLiteral(a[0]) || ts.isNoSubstitutionTemplateLiteral(a[0]))
          && ROUTE_PATH.test(a[0].getText(sf).slice(1, -1))) {
        name = n.expression.expression.name.text.toUpperCase() + " " + a[0].getText(sf).slice(1, -1);
        for (const h of a.slice(1)) {
          if (ts.isIdentifier(h)) extra.push(h.text);
          else if (ts.isPropertyAccessExpression(h)) extra.push(h.name.text);
        }
      }
    }
    let typeName = null;
    if (ts.isInterfaceDeclaration(n) || ts.isTypeAliasDeclaration(n) || ts.isEnumDeclaration(n)) typeName = n.name.text;
    else if (ts.isModuleDeclaration(n) && !ts.isStringLiteral(n.name)
             && !(n.flags & ts.NodeFlags.GlobalAugmentation))
      typeName = ts.isIdentifier(n.name) ? n.name.text : n.name.getText(sf);
    if (typeName) {
      const line = lineOf(n.getStart(sf));
      syms.push([typeName, line, []]);
    }
    if (name) {
      // Método decorado: su línea es la del primer token tras los decoradores (modificador o
      // nombre), como el `def` en Python y el method_definition de tree-sitter TS. Las
      // llamadas de los decoradores sí cuentan (callsIn recorre el nodo entero).
      // Solo lo que en tree-sitter es method_definition: un campo decorado lleva el `@` dentro
      // del nodo y su línea es la del `@` en los dos lados.
      const member = ts.isMethodDeclaration(n) || ts.isGetAccessorDeclaration(n)
                     || ts.isSetAccessorDeclaration(n) || ts.isConstructorDeclaration(n);
      const decos = member ? (n.modifiers || []).filter(ts.isDecorator) : [];
      const pos = decos.length ? ts.skipTrivia(sf.text, decos[decos.length - 1].end) : n.getStart(sf);
      const line = lineOf(pos);
      syms.push([name, line, [...new Set([...callsIn(n), ...extra])]]);
    }
  });
  // también sin símbolos: un archivo que tsc lee y donde leo saca algo es un símbolo de más
  result[f] = syms;
}
process.stdout.write(JSON.stringify(result));
