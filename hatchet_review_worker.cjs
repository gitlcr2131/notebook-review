'use strict';

const { execFile } = require('node:child_process');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { promisify } = require('node:util');
const { HatchetClient, ConcurrencyLimitStrategy } = require(
  'C:/example/hatchet-project/node_modules/@hatchet-dev/typescript-sdk/v1'
);

const WORKFLOW = 'zettel-2-notebook-review';
const WORKER = 'zettel-2-review-windows';
const ROOT = join(__dirname, '..', '..');
// 2026-12-12: the review runs directly on local Qwen. Until then this started hatchet_review_dispatch.py,
// which ran it through Hermes; to go back, restore C:/example/backups/hatchet_review_worker.cjs.
const REVIEW = join(__dirname, 'hatchet_review_direct.py');
const PYTHON = join(__dirname, '.venv', 'Scripts', 'python.exe');
const SUCCESS = new Set(['published', 'no_changes', 'settling']);

function connect() {
  const cfg = JSON.parse(readFileSync('C:/example/config/hatchet-worker.json', 'utf8').replace(/^\uFEFF/, ''));
  const endpoint = cfg.server_url + ' ' + cfg.host_port;
  const local = endpoint === 'http://127.0.0.1:18888 127.0.0.1:17077' && cfg.tls_strategy === 'none';
  // T36: prod Hatchet (hatchet), TLS left at the SDK default.
  const prod = endpoint === 'https://hatchet.example.ts.net hatchet.example.ts.net:7077' &&
    cfg.tls_strategy === undefined;
  if (!(local || prod) || !cfg.token) throw new Error('Expected local or prod Hatchet configuration');
  process.env.no_grpc_proxy = [process.env.no_grpc_proxy || process.env.no_proxy, '127.0.0.1'].filter(Boolean).join(',');
  return HatchetClient.init({
    token: cfg.token, api_url: cfg.server_url, host_port: cfg.host_port,
    ...(local ? { tls_config: { tls_strategy: 'none' } } : {}), healthcheck: { enabled: false }, log_level: 'WARN',
  }, {}, { proxy: false });
}

async function review(_input, ctx) {
  const runId = ctx.workflowRunId();
  if (!/^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(runId)) throw new Error('Invalid Hatchet run ID');
  const run = promisify(execFile);
  let stdout;
  try {
    ({ stdout } = await run(PYTHON, ['-I', '-B', '-X', 'utf8', REVIEW, runId], {
      cwd: ROOT, encoding: 'utf8', windowsHide: true, timeout: 23 * 60_000, maxBuffer: 256 * 1024,
      signal: ctx.abortController.signal,
    }));
  } catch (error) {
    // The child output may contain local diagnostics. Do not copy it to Hatchet.
    throw new Error(`Notebook review did not confirm completion (${error.name})`);
  }
  const result = JSON.parse(stdout.trim().split(/\r?\n/).at(-1));
  if (!SUCCESS.has(result.status)) throw new Error(`Notebook review failed: ${result.reason}`);
  return result;
}

async function main() {
  const [action] = process.argv.slice(2);
  if (!['worker', 'verify-run'].includes(action)) throw new Error('Unsupported review worker action');
  const hatchet = connect();
  const workflow = hatchet.task({
    name: WORKFLOW,
    executionTimeout: '25m', scheduleTimeout: '3m', retries: 0,
    concurrency: {
      expression: "'zettel-2-notebook-review'", maxRuns: 1,
      limitStrategy: ConcurrencyLimitStrategy.CANCEL_NEWEST,
    },
    fn: review,
  });
  if (action === 'worker') {
    const worker = await hatchet.worker(WORKER, { slots: 1, workflows: [workflow] });
    await worker.start();
    return;
  }
  const result = await workflow.runNoWait({});
  console.log(JSON.stringify({ hatchet_run_id: await result.runId }));
}

if (require.main === module) {
  main().catch(error => {
    console.error(`Hatchet notebook review did not start (${error.name})`);
    process.exitCode = 1;
  });
}

module.exports = { review };
