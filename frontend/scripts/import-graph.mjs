import { dirname, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

const defaultProject = fileURLToPath(new URL('../tsconfig.json', import.meta.url));
const imports = text => ts.preProcessFile(text, true, true);

export function buildGraph(project = defaultProject) {
  const root = dirname(resolve(project));
  const config = ts.readConfigFile(project, ts.sys.readFile);
  const parsed = ts.parseJsonConfigFileContent(config.config || {}, ts.sys, root, {}, project);
  const problems = config.error ? [config.error] : parsed.errors;
  if (problems.length) {
    throw Error(problems.map(d => ts.flattenDiagnosticMessageText(d.messageText, '\n')).join('\n'));
  }
  const program = ts.createProgram(parsed.fileNames, { ...parsed.options, noEmit: false, noEmitOnError: false });
  const sources = program.getSourceFiles().filter(file =>
    !program.isSourceFileDefaultLibrary(file) && !program.isSourceFileFromExternalLibrary(file));
  const localName = path => relative(root, path).split(sep).join('/');
  const files = new Set(sources.map(file => localName(file.fileName)));
  const runtime = new Map();
  // Compare the source imports with the compiler's actual JavaScript output.
  // This handles elided value imports, mixed imports and generated JSX dependencies.
  program.emit(undefined, (name, js, _bom, _error, originals) => {
    if (/\.(?:[cm]?js|jsx)$/.test(name)) {
      for (const file of originals ?? []) {
        runtime.set(file.fileName, new Set(imports(js).importedFiles.map(ref => ref.fileName)));
      }
    }
  });
  const canonical = ts.sys.useCaseSensitiveFileNames ? name => name : name => name.toLowerCase();
  const cache = ts.createModuleResolutionCache(root, canonical, parsed.options);
  const aliases = Object.entries(parsed.options.paths ?? {});
  function resolveImport(specifier, from, references) {
    if (references.referencedFiles.some(ref => ref.fileName === specifier)) {
      const file = resolve(dirname(from), specifier);
      if (!ts.sys.fileExists(file)) return { to: null };
      const to = localName(file);
      files.add(to);
      return { to };
    }
    if (references.typeReferenceDirectives.some(ref => ref.fileName === specifier)) {
      const { resolvedTypeReferenceDirective: type } = ts.resolveTypeReferenceDirective(specifier, from, parsed.options, ts.sys);
      const file = type?.resolvedFileName && localName(type.resolvedFileName);
      return file && files.has(file) ? { to: file } : { to: specifier, external: true };
    }
    const { resolvedModule } = ts.resolveModuleName(specifier, from, parsed.options, ts.sys, cache);
    if (resolvedModule) {
      const path = localName(resolvedModule.resolvedFileName);
      return files.has(path) ? { to: path } : { to: specifier, external: true };
    }

    // The compiler accepts ambient asset declarations. Resolve the physical file for the graph.
    const candidates = [];
    if (specifier.startsWith('.')) candidates.push(resolve(dirname(from), specifier));
    for (const [pattern, targets] of aliases) {
      const [prefix, suffix] = pattern.split('*');
      const match = suffix === undefined
        ? specifier === prefix
        : specifier.startsWith(prefix) && specifier.endsWith(suffix);
      if (match) {
        const capture = specifier.slice(prefix.length, specifier.length - (suffix?.length ?? 0));
        for (const target of targets) {
          candidates.push(resolve(parsed.options.baseUrl ?? parsed.options.pathsBasePath ?? root, target.replace('*', capture)));
        }
      }
    }
    if (!candidates.length) return { to: specifier, external: true };
    const asset = candidates.find(ts.sys.fileExists);
    if (!asset) return { to: null };
    const to = localName(asset);
    files.add(to);
    return { to };
  }

  const edges = [];
  for (const file of [...sources].sort((a, b) => {
    return a.fileName < b.fileName ? -1 : a.fileName > b.fileName ? 1 : 0;
  })) {
    const from = localName(file.fileName);
    const references = imports(file.text);
    const emitted = runtime.get(file.fileName) ?? new Set();
    const specifiers = new Set([
      ...references.importedFiles.map(ref => ref.fileName),
      ...references.referencedFiles.map(ref => ref.fileName),
      ...references.typeReferenceDirectives.map(ref => ref.fileName),
      ...emitted,
    ]);
    for (const specifier of [...specifiers].sort()) {
      const kind = emitted.has(specifier) ? 'runtime' : 'type';
      edges.push({ from, specifier, kind, ...resolveImport(specifier, file.fileName, references) });
    }
  }
  return { files: [...files].sort(), edges };
}

export function checkGraph({ files, edges }) {
  const problems = [];
  const outgoing = new Map(files.map(file => [file, []]));
  for (const { from, to, specifier, kind, external } of edges) {
    if (external) continue;
    if (!to) {
      problems.push(`Unresolved import: ${from} -> ${specifier}`);
      continue;
    }
    if (from.startsWith('src/domain/') && !to.startsWith('src/domain/')) {
      problems.push(`Domain dependency: ${from} -> ${to} (${kind})`);
    }
    if (kind === 'runtime') outgoing.get(from).push(to);
  }
  const visited = new Set();
  const path = [];
  function visit(file) {
    const ancestor = path.indexOf(file);
    if (ancestor !== -1) {
      problems.push('Runtime cycle: ' + [...path.slice(ancestor), file].join(' -> '));
      return;
    }
    if (visited.has(file)) return;
    visited.add(file);
    path.push(file);
    for (const next of outgoing.get(file)) visit(next);
    path.pop();
  }
  for (const file of files) visit(file);
  return problems;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const args = process.argv.slice(2);
  const check = args.includes('--check');
  const graph = buildGraph(args.find(arg => !arg.startsWith('--')) ?? defaultProject);
  if (check) {
    const issues = checkGraph(graph);
    if (issues.length) {
      console.error(issues.join('\n'));
      process.exitCode = 1;
    } else {
      console.log(`${graph.files.length} files, ${graph.edges.length} dependencies. Architecture checks passed.`);
    }
  } else {
    console.log(JSON.stringify(graph, null, 2));
  }
}
