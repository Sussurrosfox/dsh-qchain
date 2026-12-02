// scripts/test_dispatch_ref_selfderive.mjs — P8 缺陷 A：request_ref → self 工作区反推
// 运行：node --test scripts/test_dispatch_ref_selfderive.mjs（插件根目录）
//
// 事故复盘（2026-11-27 实测）：request_ref 写相对路径 `.pd/agent-requests/dsp-x.json`
// 且不传 self_dir 时，旧口径先按「路径线索 + cwd 邻近」探测 self 工作区，正好落到
// 宿主 cwd 旁那个「碰巧也像工作区」的旧工程（实测 D:\Scripts），于是明明给了正确的
// 派发单路径，却报「未解析到待派发请求」。
//
// 本次覆盖：
//   P8REF-01  ref = `.pd/agent-requests/<id>.json`，cwd 是冒牌工作区，注册表指向真工程
//             → self 解析到真 self（.pd/dispatch_debug.log 落在真 self，冒牌处一个字节都不写）
//   P8REF-02  ref 只给文件名（`<id>.json`）→ 仍按「谁真的拥有这张派发单」唯一反推
//   P8REF-03  两个工作区都拥有同名派发单 → 歧义不猜，退化为原有探测并给可自救报错
//   P8REF-04  显式 self_dir 在场 → 反推一律关闭（绝不跨工作区读 A 写 B）
//
// 所有写盘一律落在 os.tmpdir() 的临时工程内；不启动流水线、不调用真实模型。
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');

// ---------------------------------------------------------------- 夹具工具
function w(p, text) {
  fs.mkdirSync(path.dirname(p), { recursive: true });
  fs.writeFileSync(p, text, 'utf8');
}

const norm = (p) => path.resolve(String(p || '')).replace(/[\\/]+$/, '');
const key = (p) => {
  const abs = norm(p);
  return process.platform === 'win32' ? abs.toLowerCase() : abs;
};
const samePath = (a, b) => key(a) === key(b);

/** 造一个「像工作区」的工程：proj/self 带 .pd/agent-requests 与 config.yaml。 */
function mkProject(label) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), `qchain-p8ref-${label}-`));
  const proj = path.join(root, '工程');
  const selfDir = path.join(proj, 'self');
  fs.mkdirSync(path.join(selfDir, '.pd', 'agent-requests'), { recursive: true });
  w(path.join(selfDir, 'config.yaml'), 'agent_dispatch: safe\nagent_max_concurrency: 0\n');
  return { root, proj, selfDir };
}

/** 冒牌工作区：cwd 附近那个「碰巧也像工作区」的旧工程（有 .pd 即算工作区）。 */
function mkDecoy(label) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), `qchain-p8ref-decoy-${label}-`));
  fs.mkdirSync(path.join(root, '.pd', 'agent-requests'), { recursive: true });
  w(path.join(root, 'config.yaml'), 'agent_dispatch: safe\nagent_max_concurrency: 0\n');
  return root;
}

function requestOf(id, extra = {}) {
  return {
    dispatch_id: id,
    batch_id: 'bat-p8-ref',
    run_id: 'run-1',
    stage: 'T2_SEC1',
    role: 'author',
    prompt_file: 'subagent_prompt.md',
    artifacts: ['sec1.tex'],
    instruction: `MARK-${id} 写作 sec1`,
    command: 'true',
    before: {},
    status: 'pending',
    max_retries: 0,
    context: { section_id: 'sec1' },
    ...extra,
  };
}

/** 装载 qchain_dispatch：registry 传入即模拟宿主 workspaceRegistry。 */
async function loadTool({ registry = [] } = {}) {
  const tools = {};
  const registryStub = {
    list: () => registry.map((p) => ({ path: p })),
    register: () => {},
  };
  const ctx = {
    tools: {
      register(def) { tools[def.name] = def; },
      // 不提供 subagent：派发阶段会以「宿主 subagent 工具不可用」立刻收尾，
      // 本文件的断言只看 self 解析口径，不跑真实派发。
      get() { return undefined; },
    },
    get(name) {
      if (name === 'workspaceRegistry') return registryStub;
      return undefined;
    },
  };
  const mod = await import(pathToFileURL(path.join(ROOT, 'index.js')).href);
  mod.apply(ctx, { projectRoot: ROOT });
  return tools.qchain_dispatch;
}

/** 在临时 cwd 里跑一段（execute 的候选探测依赖 process.cwd()）。 */
async function inCwd(dir, fn) {
  const prev = process.cwd();
  process.chdir(dir);
  try {
    return await fn();
  } finally {
    process.chdir(prev);
  }
}

const debugLog = (selfDir) => path.join(selfDir, '.pd', 'dispatch_debug.log');
const readLog = (selfDir) => {
  const p = debugLog(selfDir);
  return fs.existsSync(p) ? fs.readFileSync(p, 'utf8') : '';
};

// ---------------------------------------------------------------- 用例
test('P8REF-01 ref=.pd/agent-requests/<id>.json + 冒牌 cwd → 反推到真 self', async () => {
  const { root, proj, selfDir } = mkProject('main');
  const decoy = mkDecoy('main');
  const id = 'dsp-p8-ref-01';
  const rel = `.pd/agent-requests/${id}.json`;
  w(path.join(selfDir, rel), JSON.stringify(requestOf(id), null, 2));
  // cwd 处那份「同名派发单」故意不存在：旧口径会把这个目录当成工作区并在此找单
  const tool = await loadTool({ registry: [proj] });
  const res = await inCwd(decoy, () => tool.execute({ request_ref: rel }, {}));

  assert.equal(samePath(res.self_dir, selfDir), true,
    `self 必须解析到真工作区 ${selfDir}，实际 ${res.self_dir}\n${res.report || ''}`);
  const log = readLog(selfDir);
  assert.match(log, /selfDir: /, `真工作区的调试日志必须写入：${debugLog(selfDir)}`);
  assert.equal(samePath(log.split('\n')[0].replace('selfDir: ', '').trim(), selfDir), true,
    `调试日志必须记录真 self，实际首行：${log.split('\n')[0]}`);
  assert.match(log, /requests: 1/, '反推成功后必须真的读到那张派发单');
  // 冒牌工作区必须零写入（读 A 写 B 的反面：这里连写都不许落到 A）
  assert.equal(fs.existsSync(debugLog(decoy)), false,
    `不得向冒牌工作区写调试日志：${debugLog(decoy)}`);
  assert.equal(fs.existsSync(path.join(decoy, '.pd', 'dispatch-runs')), false,
    '不得在冒牌工作区建派发运行目录');
  // 逐单入口必须提示可批量化（不改变语义，仅提示）
  assert.equal(typeof res.serial_reason_code, 'string', '逐单派发仍应带 serial_reason_code');
  fs.rmSync(root, { recursive: true, force: true });
  fs.rmSync(decoy, { recursive: true, force: true });
});

test('P8REF-02 ref 只给文件名 → 按「谁真正拥有它」唯一反推', async () => {
  const { root, proj, selfDir } = mkProject('bare');
  const decoy = mkDecoy('bare');
  const id = 'dsp-p8-ref-02';
  w(path.join(selfDir, '.pd', 'agent-requests', `${id}.json`),
    JSON.stringify(requestOf(id), null, 2));
  const tool = await loadTool({ registry: [proj] });
  const res = await inCwd(decoy, () => tool.execute({ request_ref: `${id}.json` }, {}));

  assert.equal(samePath(res.self_dir, selfDir), true,
    `裸文件名也必须反推到真工作区 ${selfDir}，实际 ${res.self_dir}\n${res.report || ''}`);
  assert.match(readLog(selfDir), /requests: 1/, '必须读到派发单');
  assert.equal(fs.existsSync(debugLog(decoy)), false, '不得向冒牌工作区写日志');
  fs.rmSync(root, { recursive: true, force: true });
  fs.rmSync(decoy, { recursive: true, force: true });
});

test('P8REF-03 两个工作区都拥有同名派发单 → 歧义不猜，报错可自救', async () => {
  const a = mkProject('amb-a');
  const b = mkProject('amb-b');
  const decoy = mkDecoy('amb');
  const id = 'dsp-p8-ref-03';
  // 两个工作区都有同名派发单：反推必须放弃（≥2 = 歧义），退回原有探测
  w(path.join(a.selfDir, '.pd', 'agent-requests', `${id}.json`),
    JSON.stringify(requestOf(id), null, 2));
  w(path.join(b.selfDir, '.pd', 'agent-requests', `${id}.json`),
    JSON.stringify(requestOf(id), null, 2));
  const tool = await loadTool({ registry: [a.proj, b.proj] });
  const res = await inCwd(decoy, () =>
    tool.execute({ request_ref: `.pd/agent-requests/${id}.json` }, {}));

  assert.equal(res.success, false, '歧义时不得假装成功');
  assert.match(String(res.report), /REQUEST_UNREADABLE/, '必须给出显式选择错误码');
  assert.match(String(res.report), /已尝试的路径/, '报错必须列出试过的路径（可自救）');
  assert.match(String(res.report), /也可以直接传 \.pd\/agent-requests 下的文件名（\.json）/,
    '报错必须提示可以直接传派发单文件名');
  assert.equal(res.dispatched, 0, '解析失败不得派发任何一单');
  fs.rmSync(a.root, { recursive: true, force: true });
  fs.rmSync(b.root, { recursive: true, force: true });
  fs.rmSync(decoy, { recursive: true, force: true });
});

test('P8REF-04 显式 self_dir 在场 → 反推关闭（绝不跨工作区读 A 写 B）', async () => {
  const real = mkProject('expl-real');
  const other = mkProject('expl-other');
  const id = 'dsp-p8-ref-04';
  // 派发单只存在于 real；调用方显式指定 other（里面没有这张单）
  w(path.join(real.selfDir, '.pd', 'agent-requests', `${id}.json`),
    JSON.stringify(requestOf(id), null, 2));
  const tool = await loadTool({ registry: [real.proj, other.proj] });
  const res = await tool.execute(
    { self_dir: other.selfDir, request_ref: `.pd/agent-requests/${id}.json` }, {});

  assert.equal(res.success, false, '显式 self_dir 下不得从别的工作区偷读派发单');
  assert.match(String(res.report), /REQUEST_UNREADABLE/);
  assert.equal(samePath(res.self_dir, other.selfDir), true,
    `self_dir 必须尊重显式入参 ${other.selfDir}，实际 ${res.self_dir}`);
  assert.equal(readLog(real.selfDir), '', '显式 self_dir 下真工作区不得被写入调试日志');
  fs.rmSync(real.root, { recursive: true, force: true });
  fs.rmSync(other.root, { recursive: true, force: true });
});
