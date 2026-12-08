#!/usr/bin/env node
import { spawnSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { resolve, join, dirname, delimiter } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const pkgRoot = existsSync(join(__dirname, '..', 'package.json'))
  ? resolve(__dirname, '..')
  : resolve(__dirname, '..', '..');

const {
  commandParts,
  offlineGuidance,
  resolveOrProvisionPython,
} = await import(pathToFileURL(join(pkgRoot, 'scripts', 'python-bootstrap.mjs')).href);

function printBootstrapFailure(reason) {
  const guidance = offlineGuidance(reason);
  console.error(`[bugx] ✗ 错误: 未找到可用 Python 3.11+（自动配置失败: ${guidance.reason}）。`);
  for (const step of guidance.actions) console.error(`[bugx]   - ${step}`);
  console.error(`[bugx] 或联网后重试 / 设置 BUGX_PYTHON 指向已安装的 Python 3.11+（如 ${guidance.override_hint}）。`);
  console.error('[bugx] 自检：bugx --version && bugx doctor --json');
}

// F-327 快路径：--version 只需版本号，绕过 Python 解析与候选探测
// （此前全链路 461ms：node 45ms + resolvePython 串行探测 + Python 冷启动；
//   直接读 metadata.txt 应 <50ms，耗时账目 W-001）
{
  const argv = process.argv.slice(2);
  if (argv.length === 1 && argv[0] === '--version') {
    try {
      const meta = readFileSync(join(pkgRoot, 'core', 'metadata.txt'), 'utf8');
      const ver = (meta.match(/^bugx_version:\s*"([^"]+)"/m) || [])[1];
      const bid = (meta.match(/^build_id:\s*(\d+)/m) || [])[1];
      if (ver && bid) {
        console.log(`bugx ${ver}+build.${bid}`);
        process.exit(0);
      }
    } catch { /* let the Python entry point report its authoritative version */ }
  }
}

// F-328 快路径：顶层 --help/-h 直接输出 argparse 真源快照（耗时账目 W-003）
// 快照 core/cli-help.txt 由 `python3 scripts/bump_version.py --refresh-help`
// 从 Python argparse 导出，--check 会校验快照与真源逐字一致。
// 仅当 argv 只有 help flag 时拦截：带子命令（bugx audit --help）仍走 Python
// 真源，拿到该子命令自己的帮助文本。
{
  const argv = process.argv.slice(2);
  if (argv.length === 1 && (argv[0] === '--help' || argv[0] === '-h')) {
    const snapshot = join(pkgRoot, 'core', 'cli-help.txt');
    if (existsSync(snapshot)) {
      process.stdout.write(readFileSync(snapshot, 'utf8'));
      process.exit(0);
    }
    // 快照资产缺失：走 Python argparse 真源，保证 help 永远可用。
    console.error('[bugx] 提示: core/cli-help.txt 缺失，help 走 Python 真源路径'
      + '（运行 python3 scripts/bump_version.py --refresh-help 恢复快路径）');
  }
}

const resolved = await resolveOrProvisionPython(pkgRoot, {
  autoInstall: true,
  log: (msg) => console.error(msg),
});
if (!resolved.ok || !resolved.cmd) {
  printBootstrapFailure(resolved.reason || 'no usable Python 3.11+');
  process.exit(2);
}
const pythonCmd = resolved.cmd;
const env = { ...process.env };
env.BUGX_ASSET_ROOT = env.BUGX_ASSET_ROOT || join(pkgRoot, 'core');
env.BUGX_PYTHON = pythonCmd;
env.BUGX_CLI_SOURCE = 'npm';
env.PYTHONUTF8 = env.PYTHONUTF8 || '1';
env.PYTHONIOENCODING = env.PYTHONIOENCODING || 'utf-8';
const cliDir = existsSync(join(pkgRoot, 'interfaces', 'cli'))
  ? join(pkgRoot, 'interfaces', 'cli')
  : join(pkgRoot, 'src');
env.PYTHONPATH = env.PYTHONPATH
  ? `${cliDir}${delimiter}${env.PYTHONPATH}`
  : cliDir;

const args = ['-m', 'bugx_cli.cli', ...process.argv.slice(2)];
const [pythonExecutable, pythonPrefixArgs] = commandParts(pythonCmd);
const res = spawnSync(pythonExecutable, [...pythonPrefixArgs, ...args], { stdio: 'inherit', env });

if (res.error) {
  if (res.error.code === 'ENOENT') {
    printBootstrapFailure(res.error.message);
  } else {
    console.error(`[bugx] ✗ 启动失败: ${res.error.message}`);
  }
  process.exit(1);
}
process.exit(res.status ?? 0);
