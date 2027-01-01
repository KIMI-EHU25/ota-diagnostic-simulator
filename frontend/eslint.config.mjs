import path from 'node:path';
import { defineConfig, globalIgnores } from 'eslint/config';
import reactHooks from 'eslint-plugin-react-hooks';
import tseslint from 'typescript-eslint';

const SRC_ROOT = path.resolve(import.meta.dirname, 'src');
const RECORDED_ROOT = 'source/recorded';

const LAYERS = new Set([
  'contracts',
  'source',
  'playback',
  'diagnosis',
  'format',
  'frame',
  'components',
  'pages',
]);

/**
 * Folder architecture of the comparison page.
 *
 * `forbidLayers`: folders directly below `src/` this layer must not import.
 * `forbidTargets`: paths below `src/` this layer must not import.
 * `forbidNames`: any folder or file stem this layer must not import.
 * `forbidJson`: the layer must not import JSON files.
 * `leaf`: the layer may import only files inside its own folder.
 */
const LAYER_RULES = {
  contracts: {
    leaf: true,
    reason: 'contracts are the shared vocabulary and must not depend on any other app layer',
  },
  source: {
    forbidLayers: ['components', 'pages', 'diagnosis'],
    reason: 'source must not know diagnosis, components or pages',
  },
  playback: {
    forbidLayers: ['diagnosis', 'components', 'pages'],
    reason: 'playback must not know diagnosis, components or pages',
  },
  diagnosis: {
    forbidLayers: ['source', 'playback', 'components', 'pages'],
    forbidNames: ['vehicles', 'scenarios'],
    reason: 'diagnosis must not import source, vehicles, scenarios, playback, components or pages',
  },
  frame: {
    forbidLayers: ['contracts', 'source', 'playback', 'diagnosis', 'components', 'pages'],
    reason: 'frame is shared by all documents and must not know any of them',
  },
  format: {
    leaf: true,
    reason: 'format is a leaf helper layer and must not import any app layer',
  },
  components: {
    forbidLayers: ['playback'],
    forbidTargets: [RECORDED_ROOT],
    forbidJson: true,
    reason: 'components must not import source/recorded, playback or recorded JSON',
  },
  pages: {
    forbidLayers: ['playback'],
    forbidTargets: [RECORDED_ROOT],
    forbidJson: true,
    reason: 'pages must not import source/recorded, playback or recorded JSON',
  },
};

/**
 * Three documents that must not know each other: the technician's, the lab and the evaluation.
 * What all of them may use knows none of them.  Everything that is not named here is the
 * technician's.
 */
const SHARED = /^(format|frame)(\/|$)|^source\/live\/ask(\.ts)?$|^styles\.css$/;

function contextOf(relativePath) {
  const [first] = relativePath.split('/');
  if (first === 'lab' || first === 'evaluation') return first;
  return SHARED.test(relativePath) ? 'shared' : 'technician';
}

const toPosix = (value) => value.split(path.sep).join('/');

// A layer is normally a folder (`contracts/reading.ts`); a single file such as
// the scaffold's `contracts.ts` counts as the same layer.
function layerOf(relativePath) {
  const [first] = relativePath.split('/');
  if (LAYERS.has(first)) {
    return first;
  }
  const stem = first.replace(/\.[^.]+$/, '');
  return LAYERS.has(stem) ? stem : null;
}

/**
 * Resolve an import specifier to the space below `src/`. Package imports are
 * ignored; relative paths, the `@/` alias and Vite's `/src/` root imports are
 * resolved so the boundary does not depend on how an import is spelled.
 */
function resolveSpecifier(specifier, importer) {
  const clean = specifier.split(/[?#]/)[0];

  let absolute;
  if (clean.startsWith('@/')) {
    absolute = path.join(SRC_ROOT, clean.slice(2));
  } else if (clean.startsWith('.')) {
    absolute = path.resolve(path.dirname(importer), clean);
  } else if (clean.startsWith('/src/')) {
    absolute = path.join(SRC_ROOT, clean.slice('/src/'.length));
  } else if (clean.startsWith('/')) {
    return { kind: 'outside' };
  } else {
    return { kind: 'package' };
  }

  const rel = toPosix(path.relative(SRC_ROOT, absolute));
  if (rel === '..' || rel.startsWith('../') || path.isAbsolute(rel)) {
    return { kind: 'outside' };
  }
  return { kind: 'inside', rel };
}

const architectureRule = {
  meta: {
    type: 'problem',
    docs: {
      description: 'Enforce the folder architecture of the comparison page',
    },
    schema: [],
    messages: {
      boundary: '{{from}} must not import "{{specifier}}": {{reason}}.',
      outside:
        '{{from}} must not import "{{specifier}}": imports must stay inside frontend/src (no engine internals, scripts or public recording files).',
      context:
        '{{from}} ({{own}}) must not import "{{specifier}}" ({{other}}): technician, lab and evaluation share only format, frame, styles.css and source/live/ask.ts.',
      hidden:
        '{{from}} loads something whose name is not written out: the borders between technician, lab and evaluation cannot be checked.',
      recorded:
        '{{from}} must not import "{{specifier}}": only src/main.tsx and src/source/** may use the recorded source adapter.',
    },
  },
  create(context) {
    const filename = context.filename;

    if (!filename.startsWith(`${SRC_ROOT}${path.sep}`)) {
      return {};
    }

    const fromFile = toPosix(path.relative(SRC_ROOT, filename));
    const fromLayer = layerOf(fromFile);

    function check(node, specifier) {
      const resolved = resolveSpecifier(specifier, filename);

      if (resolved.kind === 'package') {
        return;
      }

      const report = (messageId, reason) =>
        context.report({
          node,
          messageId,
          data: { from: fromFile, specifier, reason },
        });

      if (resolved.kind === 'outside') {
        report('outside');
        return;
      }

      const target = resolved.rel;
      const own = contextOf(fromFile);
      const other = contextOf(target);
      if (other !== own && other !== 'shared') {
        context.report({
          node,
          messageId: 'context',
          data: { from: fromFile, specifier, own, other },
        });
        return;
      }
      const segments = target.split('/');
      const targetLayer = layerOf(target);
      const targetStem = path.posix.basename(target).replace(/\.[^.]+$/, '');

      // Only main.tsx chooses the concrete source; source/** owns its internals.
      if (
        (target === RECORDED_ROOT || target.startsWith(`${RECORDED_ROOT}/`)) &&
        fromFile !== 'main.tsx' &&
        fromLayer !== 'source'
      ) {
        report('recorded');
        return;
      }

      // Root files (other than main.tsx) only receive the two gates above.
      if (fromLayer === null) {
        return;
      }

      const rules = LAYER_RULES[fromLayer];

      if (rules.leaf && targetLayer !== fromLayer) {
        report('boundary', rules.reason);
        return;
      }

      if (targetLayer !== null && rules.forbidLayers?.includes(targetLayer)) {
        report('boundary', rules.reason);
        return;
      }

      if (
        rules.forbidTargets?.some((prefix) => target === prefix || target.startsWith(`${prefix}/`))
      ) {
        report('boundary', rules.reason);
        return;
      }

      if (rules.forbidJson && target.toLowerCase().endsWith('.json')) {
        report('boundary', rules.reason);
        return;
      }

      if (rules.forbidNames?.some((name) => segments.includes(name) || targetStem === name)) {
        report('boundary', rules.reason);
      }
    }

    return {
      ImportDeclaration(node) {
        check(node.source, node.source.value);
      },
      ExportNamedDeclaration(node) {
        if (node.source) {
          check(node.source, node.source.value);
        }
      },
      ExportAllDeclaration(node) {
        check(node.source, node.source.value);
      },
      ImportExpression(node) {
        if (node.source.type === 'Literal' && typeof node.source.value === 'string') {
          check(node.source, node.source.value);
        } else if (
          node.source.type === 'TemplateLiteral' &&
          node.source.expressions.length === 0 &&
          typeof node.source.quasis[0]?.value.cooked === 'string'
        ) {
          check(node.source, node.source.quasis[0].value.cooked);
        } else {
          context.report({ node, messageId: 'hidden', data: { from: fromFile } });
        }
      },
      TSImportType(node) {
        check(node, (node.source ?? node.argument.literal).value);
      },
      // `new URL('../lab/x.ts', import.meta.url)` and `import.meta.glob` load files as well.
      MetaProperty(node) {
        const { parent } = node;
        if (parent.type !== 'MemberExpression') return;
        if (parent.property.name === 'env') return;
        context.report({ node, messageId: 'hidden', data: { from: fromFile } });
      },
    };
  },
};

const tsFiles = ['**/*.{ts,tsx}'];
const sourceFiles = ['src/**/*.{ts,tsx}'];

export default defineConfig([
  globalIgnores([
    'dist/**',
    'dist-live/**',
    'node_modules/**',
    '.vite/**',
    'public/**',
    'coverage/**',
    'playwright-report/**',
    'test-results/**',
  ]),
  {
    files: tsFiles,
    extends: [tseslint.configs.recommended],
    rules: {
      '@typescript-eslint/no-unused-vars': [
        'error',
        { argsIgnorePattern: '^_', varsIgnorePattern: '^_', caughtErrorsIgnorePattern: '^_' },
      ],
    },
  },
  {
    files: ['**/*.{js,mjs,cjs}'],
    rules: {
      eqeqeq: 'error',
      'no-var': 'error',
      'prefer-const': 'error',
      'no-unused-vars': ['error', { argsIgnorePattern: '^_' }],
    },
  },
  {
    // eslint-plugin-react-hooks 7.1.1 has a `configs.flat.recommended` preset that
    // also turns on 16 React Compiler rules (purity, set-state-in-effect,
    // static-components, ...). The core hooks rules are enabled explicitly here so
    // the playback effects and timers are not blocked by compiler-only rules.
    files: sourceFiles,
    plugins: { 'react-hooks': reactHooks },
    rules: {
      'react-hooks/rules-of-hooks': 'error',
      'react-hooks/exhaustive-deps': 'warn',
    },
  },
  {
    files: sourceFiles,
    ignores: ['src/**/*.test.{ts,tsx}', 'src/**/*.spec.{ts,tsx}', 'src/**/__tests__/**'],
    plugins: {
      architecture: {
        rules: { boundaries: architectureRule },
      },
    },
    rules: {
      'architecture/boundaries': 'error',
    },
  },
]);
