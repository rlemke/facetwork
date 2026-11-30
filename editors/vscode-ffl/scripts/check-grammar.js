// Tokenize .ffl files with the grammar and fail if any file ends inside an open
// block (a script { }, comment or string that never closed) or a keyword is not
// coloured as one.
// From editors/vscode-ffl:
//   npm install --no-save vscode-textmate vscode-oniguruma
//   node scripts/check-grammar.js syntaxes/ffl.tmLanguage.json $(git -C ../.. ls-files '*.ffl' | sed 's|^|../../|')

const fs = require('fs'), path = require('path');
const vsctm = require('vscode-textmate'), oniguruma = require('vscode-oniguruma');
const wasm = fs.readFileSync(require.resolve('vscode-oniguruma/release/onig.wasm')).buffer;
const onigLib = oniguruma.loadWASM(wasm).then(() => ({createOnigScanner: p => new oniguruma.OnigScanner(p), createOnigString: s => new oniguruma.OnigString(s)}));
const reg = new vsctm.Registry({onigLib, loadGrammar: async (scope) => scope === 'source.ffl' ? vsctm.parseRawGrammar(fs.readFileSync(process.argv[2], 'utf8'), 'x.json') : null});
(async () => {
  const g = await reg.loadGrammar('source.ffl');
  const files = process.argv.slice(3);
  const kw = ['andThen','yield','foreach','namespace','facet','workflow','event','schema','when','case','catch','with','script'];
  let bad = [], miss = {}, show = [];
  for (const f of files) {
    const lines = fs.readFileSync(f, 'utf8').split('\n');
    let st = vsctm.INITIAL;
    lines.forEach((ln, i) => {
      const r = g.tokenizeLine(ln, st);
      for (const t of r.tokens) {
        const txt = ln.slice(t.startIndex, t.endIndex).trim();
        const sc = t.scopes.slice(1).join(' ');
        if (kw.includes(txt) && !/keyword|storage|comment|string|source\.python|variable|entity/.test(sc)) miss[txt+' @'+path.basename(f)+':'+(i+1)] = sc;
      }
      if (show.length < 1 && /foreach/.test(ln)) show.push(r.tokens.map(t => JSON.stringify(ln.slice(t.startIndex, t.endIndex)) + '=' + (t.scopes.slice(1).pop()||'-')).join('  '));
      st = r.ruleStack;
    });
    // depth > 1 at end means an unclosed begin/end rule
    let depth = 0, s = st; while (s && s.parent) { depth++; s = s.parent; }
    if (depth > 0) bad.push(path.basename(f) + ' depth ' + depth);
  }
  console.log(JSON.stringify({files: files.length, unclosed: bad, keywordMisses: Object.entries(miss).slice(0, 15)}, null, 1));
  process.exit(bad.length || Object.keys(miss).length ? 1 : 0);
})();
