import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { Script } from 'node:vm';

test('production dashboard inline JavaScript parses without syntax errors', () => {
  const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
  const scripts = [...html.matchAll(/<script>([\\s\\S]*?)<\\/script>/g)];
  assert.ok(scripts.length > 0, 'dashboard must contain its application script');
  for (const [, source] of scripts) assert.doesNotThrow(() => new Script(source));
});
